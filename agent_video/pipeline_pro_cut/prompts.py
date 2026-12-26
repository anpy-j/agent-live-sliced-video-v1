# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）三洗漏斗（一洗全文粗捞 / 二洗导演精剪重排 / 三洗观众终审）Schema、文本格式化、分块与 Prompt。"""
from __future__ import annotations

from typing import Any

from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError
from ..pipeline_versions import PRO_CUT_DEFAULT_TARGET
from .compliance import check_pro_cut_compliance

# --------------------------------------------------------------------- 常量配置

WASH1_SINGLE_PASS_MAX_CHARS = 28_000
WASH1_CHUNK_MAX_CHARS = 22_000
WASH1_CHUNK_OVERLAP_CLAUSES = 6
PAUSE_BREAK_SECONDS = 3.0
MAX_HOOK_SECONDS = 7.0


def resolve_wash1_pool_target(target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET) -> tuple[int, int]:
    """按成片目标时长动态计算一洗干货池目标体量（默认 110–130s → 208–286s，约 210–280s）。"""
    low_target, high_target = float(target_seconds[0]), float(target_seconds[1])
    effective_max = max(low_target, high_target)
    pool_low = max(180, int(round(effective_max * 1.6)))
    pool_high = max(240, int(round(effective_max * 2.2)))
    if pool_high < pool_low + 40:
        pool_high = pool_low + 40
    return (pool_low, pool_high)


def estimate_punchy_clip_range(target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET) -> tuple[int, int]:
    """按 2–8s 短平快金句节奏估算目标片长对应的理想合并段数区间（默认 110–130s → 20–35 段）。"""
    low, high = float(target_seconds[0]), float(target_seconds[1])
    effective_low = min(low, high)
    effective_high = max(low, high)
    min_clips = max(8, int(round(effective_low / 5.5)))
    max_clips = max(min_clips + 6, int(round(effective_high / 3.7)))
    return (min_clips, max_clips)


WASH1_POOL_TARGET_SECONDS = resolve_wash1_pool_target(PRO_CUT_DEFAULT_TARGET)

# ------------------------------------------------------------------ 公共合规红线文案

_DOUYIN_COMPLIANCE_BLOCK = (
    "【抖音严格合规红线（最高优先级，绝不允许任何违规漏网！）】\n"
    "- ❌ **严禁任何价格/数字报价/比价/优惠券/折扣/满减**（含 Whisper 同音漏网，如「有圈2819」「卖到3900」「1000出头」「900多买」「瞒减」「顶圈」「几千块」「拍一发二」），**绝不追求价格锚点**！\n"
    "- ❌ **严禁任何奢侈品/大牌名称、谐音、专柜款号及仿大牌表述**（如 MaxMara / Maslara / Manuela / 101801 / 1018 / 四大金刚 / Loro Piana / 香奈儿 / 爱马仕 / 大牌同款 / 平替）；\n"
    "- ❌ **严禁广告法极限词**（如「最贵」「全网第一」「绝对第一」「整个互联网第一」「最高版本」）；\n"
    "- ❌ **严禁直播间串场开场白**（如「没有买双排扣的可以看一下这一件」「没抢到上一款的看这件」——抖音路人完全听不懂！）；\n"
    "- ✅ **明确放行**：允许「万元级别」「穿进专柜毫无压力」以及所有真实面料/工艺/尺寸/体感/耐穿数字（如 10微米、78/22、120厘米、1%–5%、零下30度、穿20年）。\n"
)

# ------------------------------------------------------------------ JSON Schema

WASH1_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "main_product": {"type": "string", "minLength": 1},
        "core_selling_points": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string"},
        },
        "selected_ids": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "integer", "minimum": 0},
        },
        "summary": {"type": "string"},
    },
    "required": ["main_product", "core_selling_points", "selected_ids", "summary"],
}

WASH2_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "main_product": {"type": "string", "minLength": 1},
        "hook_reason": {"type": "string"},
        "sections": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "role": {"type": "string", "enum": list(ORDER_SECTION_ROLES)},
                    "topic": {"type": "string"},
                    "ids": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "integer", "minimum": 0},
                    },
                },
                "required": ["role", "topic", "ids"],
            },
        },
        "ordered_ids": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "integer", "minimum": 0},
        },
    },
    "required": ["main_product", "hook_reason", "sections", "ordered_ids"],
}

WASH3_ISSUE_TYPES: tuple[str, ...] = (
    "compliance_violation",
    "bad_opening_connector",
    "overlong_segment",
    "bloated_or_live_filler",
    "bad_opening",
    "truncated_sentence",
    "fragmented_or_disordered",
    "fluff_or_qa",
    "repetition",
    "off_product_or_break",
)

OVERLONG_SLIM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "replacements": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "clip_index": {"type": "integer", "minimum": 1},
                    "keep_ids": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "integer", "minimum": 0},
                    },
                    "reason": {"type": "string"},
                },
                "required": ["clip_index", "keep_ids", "reason"],
            },
        },
        "replenish_ids": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
        },
    },
    "required": ["replacements", "replenish_ids"],
}

WASH3_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "approved": {"type": "boolean"},
        "verdict_summary": {"type": "string"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "type": {"type": "string", "enum": list(WASH3_ISSUE_TYPES)},
                    "affected_ids": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 0},
                    },
                    "reason": {"type": "string"},
                },
                "required": ["type", "affected_ids", "reason"],
            },
        },
        "revised_sections": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "role": {"type": "string", "enum": list(ORDER_SECTION_ROLES)},
                    "topic": {"type": "string"},
                    "ids": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "integer", "minimum": 0},
                    },
                },
                "required": ["role", "topic", "ids"],
            },
        },
        "revised_ordered_ids": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
        },
    },
    "required": ["approved", "verdict_summary", "issues", "revised_sections", "revised_ordered_ids"],
}

# ------------------------------------------------------------------ 文本格式化与分块


def _clause_duration(clause: dict[str, Any]) -> float:
    return max(0.0, float(clause["end"]) - float(clause["start"]))


def format_clause_line(clause: dict[str, Any]) -> str:
    cid = int(clause["id"])
    dur = _clause_duration(clause)
    text = str(clause.get("text") or "").strip()
    return f"[{cid}|{dur:.1f}s] {text}"


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(float(seconds))))
    minutes, secs = divmod(total, 60)
    return f"{minutes:02d}:{secs:02d}"


def _group_playback_segments(ordered_ids: list[int],
                             clauses_source: list[dict[str, Any]],
                             *,
                             max_gap: float = 1.0) -> list[list[dict[str, Any]]]:
    """按源时间轴紧邻连续（间隔 <= max_gap）归并播放段，供三洗按真实连读播放段审片。"""
    if not ordered_ids or not clauses_source:
        return []
    sorted_all = sorted(
        clauses_source,
        key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])),
    )
    by_id = {int(c["id"]): c for c in sorted_all}
    rank_by_id = {int(c["id"]): idx for idx, c in enumerate(sorted_all)}

    groups: list[list[dict[str, Any]]] = []
    for raw_cid in ordered_ids:
        cid = int(raw_cid)
        clause = by_id.get(cid)
        if clause is None:
            continue
        if not groups:
            groups.append([clause])
            continue
        prev = groups[-1][-1]
        prev_rank = rank_by_id[int(prev["id"])]
        curr_rank = rank_by_id[cid]
        gap = float(clause["start"]) - float(prev["end"])
        if curr_rank == prev_rank + 1 and (-1e-6 <= gap <= max_gap + 1e-9):
            groups[-1].append(clause)
        else:
            groups.append([clause])
    return groups


def format_clauses_compact(clauses: list[dict[str, Any]],
                           *,
                           pause_gap: float = PAUSE_BREAK_SECONDS) -> str:
    """将子句按时间顺序格式化为紧凑带编号全文，相邻间隔 > pause_gap 秒时插入空行。"""
    if not clauses:
        return ""
    ordered = sorted(clauses, key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])))
    lines: list[str] = []
    prev_end: float | None = None
    for clause in ordered:
        start = float(clause["start"])
        if prev_end is not None and (start - prev_end) > pause_gap:
            lines.append("")
        lines.append(format_clause_line(clause))
        prev_end = float(clause["end"])
    return "\n".join(lines)


def split_clauses_into_chunks(clauses: list[dict[str, Any]],
                              *,
                              single_pass_max_chars: int = WASH1_SINGLE_PASS_MAX_CHARS,
                              chunk_max_chars: int = WASH1_CHUNK_MAX_CHARS,
                              overlap_clauses: int = WASH1_CHUNK_OVERLAP_CLAUSES,
                              pause_gap: float = PAUSE_BREAK_SECONDS
                              ) -> list[list[dict[str, Any]]]:
    """常规场次（≤ single_pass_max_chars）单次全文直喂；超长场次按停顿切为带少量重叠的大块。"""
    ordered = sorted(clauses, key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])))
    if not ordered:
        return []
    full_text = format_clauses_compact(ordered, pause_gap=pause_gap)
    if len(full_text) <= single_pass_max_chars:
        return [ordered]

    segments: list[list[dict[str, Any]]] = []
    current_seg: list[dict[str, Any]] = []
    for clause in ordered:
        if current_seg and (float(clause["start"]) - float(current_seg[-1]["end"])) > pause_gap:
            segments.append(current_seg)
            current_seg = [clause]
        else:
            current_seg.append(clause)
    if current_seg:
        segments.append(current_seg)

    bounded_segments: list[list[dict[str, Any]]] = []
    for seg in segments:
        if len(format_clauses_compact(seg, pause_gap=pause_gap)) <= chunk_max_chars:
            bounded_segments.append(seg)
            continue
        buf: list[dict[str, Any]] = []
        buf_chars = 0
        for clause in seg:
            line_len = len(format_clause_line(clause)) + 1
            if buf and buf_chars + line_len > chunk_max_chars:
                bounded_segments.append(buf)
                buf = [clause]
                buf_chars = line_len
            else:
                buf.append(clause)
                buf_chars += line_len
        if buf:
            bounded_segments.append(buf)

    chunks: list[list[dict[str, Any]]] = []
    current_chunk: list[dict[str, Any]] = []
    for seg in bounded_segments:
        candidate = current_chunk + seg
        if current_chunk and len(format_clauses_compact(candidate, pause_gap=pause_gap)) > chunk_max_chars:
            chunks.append(current_chunk)
            tail: list[dict[str, Any]] = []
            if overlap_clauses > 0:
                raw_tail = current_chunk[-overlap_clauses:]
                while raw_tail and len(format_clauses_compact(raw_tail + seg, pause_gap=pause_gap)) > chunk_max_chars:
                    raw_tail = raw_tail[1:]
                tail = raw_tail
            current_chunk = tail + seg
        else:
            current_chunk = candidate
    if current_chunk:
        chunks.append(current_chunk)

    return chunks


# ------------------------------------------------------------------ 一洗 Prompt 与校验


def build_wash1_prompt(clauses: list[dict[str, Any]],
                       *,
                       product_name: str | None = None,
                       chunk_index: int = 0,
                       chunk_total: int = 1,
                       target_seconds: tuple[float, float] | None = None,
                       target_pool_seconds: tuple[int, int] | None = None) -> str:
    compact_text = format_clauses_compact(clauses)
    total_dur = round(sum(_clause_duration(c) for c in clauses), 1)
    resolved_target = target_seconds if target_seconds is not None else PRO_CUT_DEFAULT_TARGET
    resolved_pool = (
        target_pool_seconds
        if target_pool_seconds is not None
        else resolve_wash1_pool_target(resolved_target)
    )
    pool_low, pool_high = int(resolved_pool[0]), int(resolved_pool[1])
    target_min = float(resolved_target[0])
    if chunk_total > 1:
        low_s = max(50, round(pool_low / chunk_total))
        high_s = max(80, round(pool_high / chunk_total))
        chunk_note = (
            f"【超长场次分块说明】当前为全文第 {chunk_index + 1}/{chunk_total} 块"
            f"（共 {len(clauses)} 句 / {total_dur}s）。请在本块内捞出约 {low_s}–{high_s} 秒高价值讲货句子"
            "（若本块有效干货不足则宁缺毋滥、保留全部真干货，绝不塞垃圾凑数）。\n"
        )
    else:
        chunk_note = (
            f"【全场口播概况】共 {len(clauses)} 句 / 约 {total_dur} 秒。"
            f"请捞出约 {pool_low}–{pool_high} 秒高价值讲货干货池"
            f"（若源素材有效干货本身不足 {pool_low} 秒甚至不足 {target_min:g} 秒，则宁缺毋滥、保留全部真干货，绝不塞垃圾凑数）。\n"
        )

    if product_name and str(product_name).strip():
        product_rule = (
            f"【指定主商品】本场主商品已锁定为「{str(product_name).strip()}」，`main_product` 必须围绕它输出"
            "（严禁在商品名中带入任何奢侈品/大牌名或款号），所有主推其他无关单品的句子一律剔除。\n"
        )
    else:
        product_rule = (
            "【锁定唯一主商品】通读全文锁定讲解最深的核心单品作为唯一 `main_product`"
            "（用纯品类/面料/廓形命名，如「皇室婴驼毛大衣」「羊毛刺绣半身裙」「国风宋锦小A马甲」，**严禁在商品名中写大牌名或款号**）；主推其他单品的串品句子一律剔除。\n"
        )

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是顶级抖音女装带货视频剪辑总监，正在执行【一洗 · 全文粗捞】。\n"
        "下方是主播本场直播合规筛选后的完整口播全文，每行格式为 `[id|时长s] 文本`，空行代表 >3 秒的自然停顿/换段。\n\n"
        f"{chunk_note}"
        f"{product_rule}\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}\n"
        "【核心识别纪律】\n"
        "1. **忽略 Whisper 中文同音/近音错字（观众听主播清晰原声，不是转写错字！）**：\n"
        "   - 常见同音错字如：皇室婴驼→黄氏婴驼/黄氏樱驼/黄石婴驼/黄身银驼、安第斯→安迪斯、秘鲁→碧乳/Bilu、"
        "驼绒→妥荣、强捻→强年、宋锦→送紧、精纺羊毛→惊访羊毛、羊仔纱→养子纱/羊子沙、臀围→屯围、压褶/鸭片→压片、10微米→10毂米、"
        "卫衣→位移/唯一、德绒→得容/德荣/短容、加绒→家容/加荣、蕾丝→雷丝/雷斯。\n"
        "   - 请结合发音和上下文还原真实意思，**严禁因错别字漏杀王炸 Hook、王炸面料、珍稀原料、工艺或版型卖点**！\n"
        "2. **务必完整捞出 3 类真王炸 Hook 候选（绝不因句中没出现字面品类词而漏捞！）**：\n"
        "   - 观众第 0.1 秒看画面就知道品类，以下 3 类自带停滑爆发力的句子是最高优先级干货，必须捞进干货池：\n"
        "     ① **强痛点/反差击穿**（如「红色的想买到一件高级且好看的真的很少，但这一件完全可以」「这条裙子显没有肚子」「所有腿粗屁股大腿型不好的人穿上去都会觉得很洋气」「我肚子大穿上去都显瘦」）；\n"
        "     ② **情绪/场景画面冲击**（如「这件红衣服我怕你买回去你女儿给你抢着穿」「买了一件能穿20年」「穿这件衣服站在那儿就是清冷挂的」）；\n"
        "     ③ **震撼视觉/稀缺/硬核实测**（如「会发光的皇室婴驼大衣」「这款是红色卫衣(位移)里面真算天花板了」「如果蕾丝有等级，我这一件给到夯」「零下30度去哈尔滨都不冷」）。\n"
        "3. **不因口头禅误杀真卖点**：句子含「姐妹们/宝贝/宝宝/家人们/看到了吗/真的/其实」时，只要在讲实质卖点，必须保留。\n"
        "4. **先提炼主商品与 3–5 个合规核心王炸卖点**：`core_selling_points` 全部聚焦面料/原料/工艺/版型/显瘦体感/耐穿价值，严禁包含任何大牌名、款号、价格或极限词。\n"
        f"5. **短平快金句导向（约 {pool_low}–{pool_high} 秒高密度干货池，狠刀削掉段内废话）**：\n"
        "   - 这是抖音卖货切片，不是直播录像！每个核心卖点优先从主播讲解最饱满的 1–2 个连续区间内捞出 **2–4 句最狠、最干脆的刀锋金句**（小串控制在 **2.5–8.5 秒**，绝不把 12–22 秒长独白整坨捞进来，也不要捞 `< 1.8s` 孤立无意义碎感叹句），把中间绕弯铺垫、重复举例和口水句直接跳过；但**不要为了省 1 秒跳过紧邻的关键承接句导致语义断层**，确保留下的句子语义完整不半截截断。\n"
        "   - 务必重点捞回高促单硬核实测句：保暖温标（如零下30-40度）、穿一年不起球、不粘毛顺滑实测、细节拱针、钻不刮手不刮衣、改版次数、显瘦遮小腹/藏胯等！\n"
        "6. **坚决封杀以下 5 类段内卖货废话与全部常规垃圾**：\n"
        "   - ❌ 绕弯科普/废话铺垫（如「肯定是不多的对吧」「有白的灰的还有黄的它长的还有黄的」「一辈子只有那一个月」「它在古代的时候呢因为工艺比较多嘛…」）；\n"
        "   - ❌ 段内自我复述/口水填充（如「我跟你说…能明白吗」「所以它这么亮所以它这么亮」「深灰浅灰这种感觉」「我觉得」「对吧」「看到了吗」）；\n"
        "   - ❌ 直播间喊助理/现场调度/互动闲聊（如「来大衣给我一下你看我披在肩膀上…」「宝你看漂不漂亮宝贝…咱单从过年的角度来说」）；\n"
        "   - ❌ 报菜名式堆砌（连续列举 4 种以上「搭毛衫搭毛衣搭T恤搭长袖搭衬衫搭短袖…」）；\n"
        "   - ❌ 挑色/尺码/身高答疑、场控催单/串场白、口误自纠（不是X不是Y是X）、弹幕问答口水（一样的呀对呀）、洗护保养说明（专用洗液/不机洗/干洗）、段首悬空指代（是同一种…/这个位置…）、空泛夸赞、串品句，以及任何合规红线句。\n\n"
        "【输出要求】`selected_ids` 按原文时间顺序输出且 100% 来自下方 `[id|...]`；`summary` 限制 1 句简明摘要（≤40字）。\n\n"
        f"【S2 合规口播全文】：\n{compact_text}"
    )


def validate_wash1_response(data: dict[str, Any],
                            valid_clauses: list[dict[str, Any]],
                            *,
                            product_name: str | None = None) -> dict[str, Any]:
    """严格校验一洗返回：过滤所有非法 ID 与二次合规违规 ID，去重并按原文时间序输出。"""
    if not isinstance(data, dict):
        raise AIReturnError("一洗返回不是 JSON 对象")
    raw_ids = data.get("selected_ids")
    if not isinstance(raw_ids, list):
        raise AIReturnError("一洗返回缺少 selected_ids 数组")

    valid_by_id = {int(c["id"]): c for c in valid_clauses}
    order_rank = {int(c["id"]): idx for idx, c in enumerate(
        sorted(valid_clauses, key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])))
    )}

    selected_ids: list[int] = []
    seen: set[int] = set()
    dropped_invalid: list[Any] = []
    dropped_compliance: list[int] = []
    for item in raw_ids:
        if not isinstance(item, int) or isinstance(item, bool) or item not in valid_by_id:
            dropped_invalid.append(item)
            continue
        if item in seen:
            continue
        if check_pro_cut_compliance(str(valid_by_id[item].get("text") or "")) is not None:
            dropped_compliance.append(item)
            continue
        seen.add(item)
        selected_ids.append(item)

    if not selected_ids:
        raise AIReturnError("一洗未返回任何合法且合规的 S2 子句 ID")

    selected_ids.sort(key=lambda cid: order_rank[cid])

    raw_product = str(data.get("main_product") or "").strip()
    resolved_product = (
        str(product_name).strip()
        if (product_name and str(product_name).strip())
        else raw_product
    )
    if not resolved_product:
        raise AIReturnError("一洗返回缺少有效的 main_product")

    raw_points = data.get("core_selling_points")
    points: list[str] = []
    seen_pts: set[str] = set()
    if isinstance(raw_points, list):
        for pt in raw_points:
            text = str(pt or "").strip()
            if text and text not in seen_pts:
                seen_pts.add(text)
                points.append(text)
    if not points:
        points = ["核心面料与版型卖点"]

    pool_seconds = round(sum(_clause_duration(valid_by_id[cid]) for cid in selected_ids), 3)
    return {
        "main_product": resolved_product,
        "core_selling_points": points[:6],
        "selected_ids": selected_ids,
        "summary": str(data.get("summary") or "").strip(),
        "pool_seconds": pool_seconds,
        "dropped_invalid_ids": dropped_invalid,
        "dropped_compliance_ids": dropped_compliance,
    }


# ------------------------------------------------------------------ 二洗 Prompt


def build_wash2_prompt(pool_clauses: list[dict[str, Any]],
                       target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET,
                       *,
                       main_product: str = "",
                       core_selling_points: list[str] | None = None,
                       used_hook_ids: list[int] | None = None,
                       angle: str | None = None) -> str:
    low, high = target_seconds
    mid = round((low + high) / 2.0, 1)
    pool_text = format_clauses_compact(pool_clauses)
    pool_dur = round(sum(_clause_duration(c) for c in pool_clauses), 1)
    pool_by_id = {int(c["id"]): c for c in pool_clauses}
    points = [p for p in (core_selling_points or []) if str(p).strip()]
    points_block = (
        "\n".join(f"  {idx + 1}. {pt}" for idx, pt in enumerate(points))
        if points else "  （请从下方干货池提炼本品 3–4 个最打动下单的核心大卖点）"
    )
    product_line = (
        f"【唯一主商品】{main_product}（`main_product` 请用合规纯品名，严禁带大牌名/款号，严禁串品）\n"
        if main_product else "【唯一主商品】请用合规纯品名输出 `main_product`，严禁串品。\n"
    )

    anti_collision_block = ""
    if used_hook_ids:
        id_list = ", ".join(str(x) for x in used_hook_ids)
        used_snippets = [
            f"[{uid}]{str(pool_by_id[uid].get('text') or '').strip()[:22]}"
            for uid in used_hook_ids if uid in pool_by_id
        ]
        snippet_line = f"（已用开头参考：{' / '.join(used_snippets[:4])}）" if used_snippets else ""
        anti_collision_block = (
            "\n【同素材多剪差异化硬要求（两条都要能打！）】\n"
            f"- 以下子句 ID 已在同素材历史成片开头使用过：[{id_list}]{snippet_line}。\n"
            "- 本轮 `hook` **严禁复用上述 ID**，且必须**换一条全新的高吸引力种草切入角度**"
            "（如上一剪走痛点反差，本轮优先改走情绪画面冲击或视觉/面料工艺震撼；反之亦然），"
            "并同步重排正文 3–4 个核心卖点的主次顺序与选句侧重，严禁只换第一句其余照搬！\n"
        )

    angle_block = ""
    if angle and str(angle).strip():
        angle_block = f"\n【本轮指定切入方向】{str(angle).strip()}（请优先围绕该方向挑选合规王炸开头与起承转合主线）\n"

    short_pool_note = ""
    if pool_dur < low:
        short_pool_note = (
            f"注意：当前干货池总长仅 {pool_dur:.1f}s，低于目标下限 {low:g}s；"
            "请宁缺毋滥，只输出全部高价值真干货，绝不重复拼凑或塞垃圾！\n"
        )

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是百万粉抖音女装带货短视频金牌导演，正在执行【二洗 · 起承转合种草精剪】。\n"
        "下方是一洗捞出的合规干货池（按原文时间序，`[id|时长s] 文本`，空行分隔主播连续讲解的不同区间）。\n"
        "请忽略 Whisper 中文同音错字，按主播清晰原声语义编排！\n\n"
        f"{product_line}"
        f"【核心卖点参考】\n{points_block}\n"
        f"【当前干货池体量】{len(pool_clauses)} 句 / 共 {pool_dur:.1f} 秒\n"
        f"{anti_collision_block}"
        f"{angle_block}\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}\n"
        "【核心编导结构：一条「起 → 承 → 转 → 合」种草主线（聚焦 3–4 个大卖点，绝不凑段数！）】\n"
        "- **拒绝说明书与机械凑段数**：不要为了凑段数强行拆碎句子，也不要把 8–10 个零碎点东拉西扯报菜名！请挑原文最勾人的句子，讲透一条让人想下单的完整种草主线，段与段之间严丝合缝、绝不突然跳题。\n"
        "1. **起（`hook`，3–7s）**：全片最能让人 3 秒停滑的强痛点/反差/悬念/情绪王炸（不硬锁“身材痛点”，也不强制前 5 秒字面出现品类词）。\n"
        "   - 优先顺序：① 强痛点/反差击穿（如「红色的想买到一件高级且好看的真的很少，但这一件完全可以」「这条裙子显没有肚子」） > "
        "② 情绪/场景画面冲击（如「买回去你女儿给你抢着穿」「穿20年」） > ③ 视觉稀缺/硬核实测（如「会发光的大衣」「零下30度不冷」）。\n"
        "   - ❌ **严禁伪 Hook 与残头**：禁止平铺直叙的材质/版型说明书式陈述（如「我卫衣的料子里面做了德绒」「裤子是中低腰的」——这类放正文！）；"
        "禁止首句以「而且/但是/所以/因为/然后/这种/这个/那个/其实/就是/还有/包括」残头开头；禁止尺码/挑色/直播串场白。\n"
        "2. **承（紧接 Hook 的第 2 段，绝不跳题！）**：观众听完 Hook 刚产生好奇，**第 2 段必须直接紧扣 Hook 往下解释原因、放大痛点或亮出直观证据**，"
        "与 Hook 共同组成 10–15 秒强钩子开篇！严禁第 1 段讲 A 话题、第 2 段突兀跳到无关 B 话题。\n"
        "3. **转（3–4 个核心卖点区块，块内连贯推进）**：只挑最打动女装买家下单的 3–4 个大卖点（如：颜值色感/第一眼高级感 → 核心面料/珍稀工艺 → 版型剪裁/上身显瘦效果 → 实穿对比/硬核细节证明）。\n"
        "   - **块内连贯取材铁律**：每个卖点区块内部，**优先从主播情绪最饱满、讲解最连贯的 1–2 个原素材连续区间（空行隔开的块）取材**，"
        "按原文自然顺序挑出 2–4 个短平快金句一次讲透再切换；**严禁把同一个卖点从 5 个不同时间点各抠 1 秒孤句硬拼**，严禁同块（源时间差 ≤ 25s）倒序！\n"
        "4. **合（画面代入 + 促单情绪收口，5–10s）**：用具体穿上身的场景画面、穿搭质感或耐穿情绪金句自然收口（`styling` / `cta`）。\n\n"
        "【两条硬底线（绝对不可突破！）】\n"
        "1. **绝不出现长片段（合并单段严格 ≤ 9.5 秒，理想 2.5–8.5 秒）**：\n"
        "   - 源时间轴紧邻（间隔 ≤ 1s）的连续选中子句会自然合并为一个播放段！任一合并播放段**绝对禁止 > 9.5 秒**（绝不退回 12–22 秒直播唠嗑长独白）！\n"
        "   - 遇到长讲解段必须狠刀删掉绕弯科普铺垫、自我复述口水、喊助理调度（如「来大衣给我一下」）、4+报菜名和洗护说明，只留最狠的 1–3 句刀锋金句。\n"
        "2. **杜绝 `< 1.8s` 无意义孤立碎句、突兀跳句与车轱辘复读**：\n"
        "   - 不选孤立的 `< 1.8s` 残碎感叹/过渡句（如「正肩必须正肩」「你们看一下这是里面的德绒」）；不无故跳过紧邻承接的半句话制造断层，每段末尾必须语义完整不半截截断。\n"
        "   - 主语词（品类/颜色，如“红色卫衣”）多句出现完全正常；同一非主语卖点若讲互补新信息则归拢相邻一次讲透，若只是反复报词无新信息的车轱辘只留最强 1 句。\n\n"
        f"【目标片长与输出要求】\n"
        f"- 目标总时长：**{low:g}–{high:g} 秒**（理想约 {mid:g} 秒），用真干货卖点与实测把主线讲透，严禁塞垃圾或复读凑时长。\n"
        f"{short_pool_note}"
        "- `hook_reason` ≤35字，每个 section 的 `topic` ≤12字；`ordered_ids` 必须与各 section 的 `ids` 拼接一致，100% 来自下方干货池且不重复。\n\n"
        f"【一洗高价值干货池】：\n{pool_text}"
    )


# ------------------------------------------------------------------ 三洗 Prompt


def build_wash3_prompt(wash2_result: dict[str, Any],
                       pool_by_id: dict[int, dict[str, Any]],
                       remaining_pool: list[dict[str, Any]],
                       target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET,
                       *,
                       core_selling_points: list[str] | None = None,
                       used_hook_ids: list[int] | None = None,
                       boundary_completions: list[dict[str, Any]] | None = None,
                       precheck_hints: list[dict[str, Any]] | None = None,
                       all_clauses: list[dict[str, Any]] | None = None,
                       max_gap: float = 1.0) -> str:
    low, high = target_seconds
    main_product = wash2_result["main_product"]
    total_sec = float(wash2_result["total_seconds"])
    hook_sec = float(wash2_result["hook_seconds"])

    # 将二洗脚本按实际合并后的连读播放段呈现，标清播放段号、合并后时长与源时间戳
    cid_to_sec_label: dict[int, str] = {}
    for sec in wash2_result["sections"]:
        role = sec["role"]
        topic = str(sec.get("topic") or role).strip() or role
        label = f"[{role}] {topic}"
        for cid in sec["ids"]:
            cid_to_sec_label[int(cid)] = label

    clauses_source = all_clauses if all_clauses else list(pool_by_id.values())
    ordered_ids = [int(cid) for cid in wash2_result["ordered_ids"]]
    merged_groups = _group_playback_segments(ordered_ids, clauses_source, max_gap=max_gap)

    script_lines: list[str] = []
    for seg_idx, group in enumerate(merged_groups, start=1):
        seg_start = float(group[0]["start"])
        seg_end = float(group[-1]["end"])
        seg_dur = max(0.0, seg_end - seg_start)
        labels: list[str] = []
        for clause in group:
            lbl = cid_to_sec_label.get(int(clause["id"]))
            if lbl and lbl not in labels:
                labels.append(lbl)
        sec_tag = " + ".join(labels) if labels else "[selling_point]"
        flags: list[str] = []
        if seg_dur > 9.5 + 1e-6:
            flags.append("⚠超9.5s硬红线")
        elif seg_dur > 9.0 + 1e-6:
            flags.append("⚠超9.0s预警")
        if len(group) == 1 and seg_dur < 1.8 - 1e-6:
            flags.append("⚠<1.8s极短孤句")
        flag_str = f" {' '.join(flags)}" if flags else ""
        script_lines.append(
            f"【播放段 #{seg_idx} | 合并 {seg_dur:.1f}s{flag_str} | 源 {_format_mmss(seg_start)}–{_format_mmss(seg_end)} | {sec_tag}】"
        )
        for clause in group:
            script_lines.append(format_clause_line(clause))
    script_text = "\n".join(script_lines)

    remaining_text = format_clauses_compact(remaining_pool) if remaining_pool else "（无剩余候选句）"
    remaining_dur = round(sum(_clause_duration(c) for c in remaining_pool), 1)

    completion_block = ""
    if boundary_completions:
        comp_lines = [
            f"- 紧接 `[{item['after_id']}]` 之后可补全：{format_clause_line(item['clause'])}"
            for item in boundary_completions
        ]
        completion_block = (
            "\n【边界可补全的合规紧邻下句（仅当上句被半截截断时可补入把话说完）】：\n"
            + "\n".join(comp_lines) + "\n"
        )

    precheck_block = ""
    if precheck_hints:
        hint_lines = [
            f"- [{h.get('severity', 'WARN')}] `{h.get('type', '')}`：{h.get('message', '')}"
            for h in precheck_hints
        ]
        precheck_block = (
            "\n【系统客观预检提示（逐条核实：确实有硬伤必须修正；结合语义无问题可放行）】：\n"
            + "\n".join(hint_lines) + "\n"
        )

    anti_collision_line = ""
    if used_hook_ids:
        anti_collision_line = f"- 若需替换开头，严禁使用同素材历史已用开头 ID：{used_hook_ids}。\n"

    points_line = "、".join(core_selling_points or []) or "（见成片上下文）"

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是极其挑剔的抖音女装买家连读试听官兼合规终审监制，正在执行【三洗 · 连读试听终审】。\n"
        "下方已按**真实合并播放段**展示二洗成片（含每段合并后时长与源时间戳），请像真实刷抖音买家一样从播放段 #1 一口气连读到尾（忽略 Whisper 同音错字，按主播原声理解）。\n\n"
        f"【主商品】{main_product}\n"
        f"【核心卖点参考】{points_line}\n"
        f"【二洗成片概况】共 {len(ordered_ids)} 句 / 合并为 {len(merged_groups)} 个播放段 / 总时长 {total_sec:.1f}s（开头 hook {hook_sec:.1f}s），"
        f"目标区间 {low:g}–{high:g}s。\n\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}"
        f"{precheck_block}\n"
        "【只做以下 4 项精准把关（简明直接，绝不为了改而改）】\n"
        "1. **前 10 秒吸引力与承接**（`bad_opening_connector` / `bad_opening`）：\n"
        "   - 播放段 #1 够不够炸？绝不因缺字面品类词误杀真王炸；但首句命中承接残头（而且/但是/所以/因为/然后/这种/这个/那个/其实/就是/还有/包括）、直播串场或平铺直叙说明书式伪 Hook 必须替换！\n"
        "   - **播放段 #2 有没有顺着 #1 往下接**？观众刚对 Hook 产生好奇，若 #2 突然跳到毫不相干的话题，必须立刻换成紧扣 #1 往下解释或放大痛点的顺接句！\n"
        "2. **结构顺滑度（消灭「东一句西一句」）**（`fragmented_or_disordered` / `repetition` / `off_product_or_break`）：\n"
        "   - 从 #1 连读到尾，凡出现「突然换频道、同主题散落全片多处跨大时间轴来回跳」的段落，立即归拢到所属主题区块一次讲透，或删掉突兀孤段；同讲解块（≤25s）倒序必须顺排。\n"
        "   - 主语词（品类/颜色）多句出现 100% 保留；非主语同一卖点若讲互补新信息则归拢相邻，若只是无新信息的车轱辘复读则只留最强 1 句。\n"
        "3. **严禁长片段与废话**（`overlong_segment` / `bloated_or_live_filler` / `fluff_or_qa` / `truncated_sentence`）：\n"
        "   - **凡合并播放段 > 9.5 秒**（尤其是带 `⚠超9.5s硬红线` 标记），**必须实际删除段内**铺垫/绕弯/复述子句压到 **≤ 8.5s**（注意：紧邻源子句即使拆到两个 section 仍会合并，不能只拆 section 而不删句！）。\n"
        "   - 删掉 `< 1.8s` 无意义孤立碎句（如「正肩必须正肩」）、喊助理调度/报菜名/绕弯科普/洗护说明/口误自纠/段首悬空指代；段尾半截残句用边界邻句补完或删除。\n"
        "4. **合规与体量**（`compliance_violation`）：\n"
        f"   - 保持 0 价格/券/大牌/极限词违规；总时长稳落在 **{low:g}–{high:g}s**，若删改后低于 {low:g}s，从下方剩余干货池补入紧贴当前主题、不重复的 **3–8s 完整金句**。\n\n"
        "【防撒谎门禁与输出要求】\n"
        "- 只要需要任意删改/归拢，或存在未解决 P0 硬伤（残头连接词开头、合并段 > 9.5s、严重同义复读、合规违规），**必须返回 `approved: false` 并完整输出修订后的 `revised_sections` 与 `revised_ordered_ids`**！\n"
        "- 仅当确认 0 硬伤时，才返回 `approved: true`，`issues: []`，`revised_sections: []`，`revised_ordered_ids: []`。\n"
        f"{anti_collision_line}"
        "- `revised_ordered_ids` 必须与 `revised_sections` 各段 `ids` 拼接一致，**只填方括号 `[id|...]` 内的真实子句 ID，切勿填播放段 # 编号**，所有 ID 100% 来自下方原文且不重复。\n"
        "- `verdict_summary` ≤50字，每条 `issue.reason` ≤30字，每个 `topic` ≤12字。\n\n"
        f"【二洗真实合并播放段连读脚本】：\n{script_text}\n"
        f"{completion_block}\n"
        f"【一洗剩余高价值干货池（共 {len(remaining_pool)} 句 / {remaining_dur:.1f}s，仅替换/补时长时取用）】：\n{remaining_text}"
    )


# ------------------------------------------------------ 超长段聚焦瘦身 Prompt（二次迭代兜底）


def build_overlong_slim_prompt(overlong_clips: list[dict[str, Any]],
                               by_id: dict[int, dict[str, Any]],
                               remaining_pool: list[dict[str, Any]],
                               *,
                               main_product: str,
                               current_total_seconds: float,
                               target_seconds: tuple[float, float]) -> str:
    """专门针对三洗后仍 >9.5s 的个别超长段做聚焦段内削废，不重排全片，精准压至 <=8.5s 并可补短金句。"""
    low, high = target_seconds
    blocks: list[str] = []
    for item in overlong_clips:
        cidx = int(item["clip_index"])
        dur = float(item["duration"])
        members = [int(m) for m in item["members"]]
        member_lines = "\n".join(f"  {format_clause_line(by_id[m])}" for m in members if m in by_id)
        blocks.append(f"### 超长段 #{cidx}（当前 {dur:.1f}s，含 {len(members)} 句，必须削至 ≤ 8.5s）：\n{member_lines}")

    short_remaining = [
        c for c in remaining_pool
        if 2.0 <= _clause_duration(c) <= 8.0
    ][:30]
    rem_text = format_clauses_compact(short_remaining) if short_remaining else "（无可用短金句）"

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是抖音爆款女装切片精剪师，请对下方仍超过 9.5 秒的个别超长段做【聚焦段内削废】（不改动其他段落）。\n"
        f"【主商品】{main_product} | 【当前全片时长】{current_total_seconds:.1f}s | 【目标区间】{low:g}–{high:g}s\n\n"
        "【硬规则】\n"
        "1. 对每个超长段，在 `replacements` 输出 `clip_index` 和要保留的 `keep_ids`（必须是该段原有子句 ID 的子集，按原先后顺序）：\n"
        "   - 狠刀删掉段内的绕弯铺垫、科普水话、自我复述、喊助理调度或报菜名子句；\n"
        "   - 仅保留最狠的 1–3 句刀锋金句，使该段合并后时长严格控制在 **2.5–8.5 秒（绝对 ≤ 9.5s）** 且语义完整不半截截断！\n"
        "2. 若削瘦后全片总时长会低于 "
        f"{low:g}s，请在 `replenish_ids` 从下方剩余池选入 1–4 句**与成片已有卖点绝不重复**的 3–8 秒高价值新维度短金句（如未覆盖的工艺/版型/保暖/抗起球/实测维度，严禁选已讲过的重复卖点）补回 {low:g}–{high:g}s 区间；若总时长仍 ≥ {low:g}s 则 `replenish_ids` 返回空数组 `[]`。\n"
        "3. 所有 ID 必须严格合规、来自下方原文，不编造、不重复；`reason` ≤ 20 字。\n\n"
        f"【需瘦身的超长段明细】：\n" + "\n\n".join(blocks) + "\n\n"
        f"【可选补时长短金句池（2–8s，不重复且合规）】：\n{rem_text}"
    )
