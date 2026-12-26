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
MAX_HOOK_SECONDS = 6.0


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
        "   - 这是抖音卖货切片，不是直播录像！每个卖点只捞 **1–3 句最狠、最干脆的刀锋金句**（小串控制在 **2–8 秒**，绝不把 12–22 秒长独白整坨捞进来），把中间绕弯铺垫、重复举例和口水句直接跳过；但**不要为了省 1 秒跳过紧邻的关键承接句导致语义断层**，确保留下的句子语义完整不半截截断。\n"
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
    clip_min, clip_max = estimate_punchy_clip_range(target_seconds)
    pool_text = format_clauses_compact(pool_clauses)
    pool_dur = round(sum(_clause_duration(c) for c in pool_clauses), 1)
    points = [p for p in (core_selling_points or []) if str(p).strip()]
    points_block = (
        "\n".join(f"  {idx + 1}. {pt}" for idx, pt in enumerate(points))
        if points else "  （请从下方干货池提炼本品 3–4 个最强合规硬核卖点）"
    )
    product_line = (
        f"【唯一主商品】{main_product}（`main_product` 请用合规纯品名，严禁带大牌名/款号，严禁串品）\n"
        if main_product else "【唯一主商品】请用合规纯品名输出 `main_product`，严禁串品。\n"
    )

    anti_collision_block = ""
    if used_hook_ids:
        id_list = ", ".join(str(x) for x in used_hook_ids)
        anti_collision_block = (
            "\n【多剪防撞车硬要求】\n"
            f"- 以下子句 ID 已在同素材历史成片开头使用过：[{id_list}]。\n"
            "- 本轮 `hook` 开头**严禁复用上述 ID**，必须另选一组全新的合规王炸开头，并在正文卖点侧重与结构上做出明显差异化！\n"
        )

    angle_block = ""
    if angle and str(angle).strip():
        angle_block = f"\n【本轮指定切入方向】{str(angle).strip()}（请优先围绕该方向挑选合规王炸开头与卖点主线）\n"

    short_pool_note = ""
    if pool_dur < low:
        short_pool_note = (
            f"注意：当前干货池总长仅 {pool_dur:.1f}s，低于目标下限 {low:g}s；"
            "请宁缺毋滥，只输出全部高价值真干货，绝不重复拼凑或塞垃圾！\n"
        )

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是百万粉抖音女装带货短视频金牌导演，正在执行【二洗 · 导演精剪重排】（方案 B：带货逻辑重排）。\n"
        "下方是一洗捞出的合规高价值干货池（按原文时间序，`[id|时长s] 文本`，空行代表自然停顿换段）。\n"
        "请忽略 Whisper 中文同音错字，按主播清晰原声语义编排！\n\n"
        f"{product_line}"
        f"【核心王炸卖点】\n{points_block}\n"
        f"【当前干货池体量】{len(pool_clauses)} 句 / 共 {pool_dur:.1f} 秒\n"
        f"{anti_collision_block}"
        f"{angle_block}\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}\n"
        "【硬标准 1：P0 爆款真王炸 Hook 标准（3 秒停滑，彻底封杀说明书式伪 Hook 与承接残头！）】\n"
        "1. 第一个 section 必须是 `hook`（1–2 句，总时长控制在 2.5–5.5 秒，上限不超过 6 秒）。\n"
        "2. **解绑字面品类词死锁**：观众第 0.1 秒看视频画面就知道卖什么品类，**绝不强制要求前 5 秒字面出现品类词**（品类词及同音字如 位移=卫衣/雷丝=蕾丝 仅作辅助识别）！一切以**能否让刷抖音的路人瞬间停下滑屏**为唯一标准（不硬锁“身材痛点”）。\n"
        "3. **按以下 3 类真王炸 Hook 优先级挑选开头**：\n"
        "   - ① **强痛点/反差击穿（最高优）**：如「红色的想买到一件高级且好看的真的很少，但这一件完全可以」「这条裙子显没有肚子」「所有腿粗屁股大腿型不好的人穿上去都会觉得很洋气」「我肚子大穿上去都显瘦」；\n"
        "   - ② **情绪/场景画面冲击**：如「这件红衣服我怕你买回去你女儿给你抢着穿」「买了一件能穿20年」「穿这件衣服站在那儿就是清冷挂的」；\n"
        "   - ③ **震撼视觉/稀缺/硬核实测**：如「会发光的皇室婴驼大衣」「这款是红色卫衣(位移)里面真算天花板了」「如果蕾丝有等级，我这一件给到夯」「零下30度去哈尔滨都不冷」。\n"
        "4. **明确拉黑“伪 Hook”（严禁当开头！）**：\n"
        "   - ❌ **平铺直叙的材质/版型说明书式陈述**：如「我卫衣的料子里面做了德绒」「裤子是中低腰的」「大身做到的是50精纺羊毛」——这类属于**正文卖点**，放正文里讲，绝不能当开头！\n"
        "   - ❌ **承接残头句（代码+Prompt 硬禁！）**：开头首句严禁以「而且/但是/所以/因为/然后/这种/这个/那个/其实/就是/还有/包括」等残缺承接词开头！\n"
        "   - ❌ **尺码/挑色/直播串场答疑**：如「没有买双排扣的可以看一下这一件」「1米6以上穿长的」「年纪小买灰的」、大牌名/款号/价格报价、寒暄废话。\n\n"
        "【硬标准 2：抖音卖货切片「短平快金句节奏 + 同主题归拢 + 段内削废」铁律】\n"
        "1. **黄金单段时长 2–8 秒，合并后单段硬红线 ≤ 9.5 秒（绝对禁止 12–22 秒超长直播唠嗑段！）**：\n"
        "   - 每个卖点只留 **1–3 句最狠、最干脆的刀锋金句**（说清结论、数字、体感或反差即止），**狠刀削掉段内铺垫、绕弯科普、自我复述和口头禅**！\n"
        "   - 标杆示范：\n"
        "     * 原色：只留「花色是染不出来的，这个原色是长出来的」（4–5s），砍掉前面 15 秒白灰黄羊驼科普；\n"
        "     * 细度：只留「国产羊驼毛直径20微米，我们这件10微米直径」（5s），砍掉 12 秒“我跟你说能明白吗20到60”；\n"
        "     * 织法：只留「它是四重纬不是普通三重纬，织得更密更挺括基本不出褶」（6–8s），砍掉前面 10 秒古代官服铺垫；\n"
        "     * 叠穿：只留「搭个大衣也不窝囊，而且这个钻根本不刮手不刮衣服」（3–4s），砍掉“来大衣给我一下…”现场调度！\n"
        f"2. **同主题归拢一次讲透 + 拒绝车轱辘复读（{low:g}–{high:g} 秒高密度多维覆盖）**：\n"
        "   - 主线：**真王炸开头 (`hook`) → 原料/面料金句 → 工艺/版型金句 → 硬核实测证明 (`proof`) → 穿搭/场景与简短收口**。\n"
        "   - **主语词（品类/颜色，如“红色卫衣”）多句出现完全正常**；但对同一**非主语核心卖点**（如德绒/蕾丝/微弹/领型/中低腰）：\n"
        "     * 若讲的是**不同维度/互补新信息**（如一句讲德绒不厚不显壮、一句讲德绒控温保暖），**全部保留并归拢在相邻区块一次讲透再切换**（不要第 1 段讲一句、隔 40 秒第 13 段再蹦一句）；\n"
        "     * 若只是**反复报词无新信息的车轱辘**（如连说 4 句“做了德绒/加了德绒/双面德绒”或 3 处重复“配牛仔裤好看”），只留最强 1 句！\n"
        "3. **保持顺畅衔接，绝不硬砍造断层或留孤句**：\n"
        "   - 严禁同块倒序（源时间差 ≤ 25s 的同讲解句必须保原序）；\n"
        "   - **不要为了砍 1 秒强行跳过中间紧邻承接句造成断层**（如 `[22]→[24]` 跳过 `[23]`），也不要塞入 1.1s 无信息孤句；每段末尾必须是语义完整的陈述/反问句，绝不半路截断。\n"
        "4. **封杀 5 类段内卖货废话**：①绕弯科普铺垫（肯定是不多的对吧/一辈子只有那一个月/古代官服长铺垫）；②自我复述口水（我跟你说能明白吗/所以它这么亮复读）；③喊助理互动调度（来大衣给我一下/漂不漂亮宝贝）；④4种以上报菜名（搭毛衫搭毛衣搭T恤搭长袖…）；⑤洗护说明书/口误自纠/弹幕口水/段首悬空指代。\n\n"
        f"【硬标准 3：{low:g}–{high:g}s 高密度容错体量】\n"
        f"- 目标总时长：**{low:g}–{high:g} 秒**（理想约 {mid:g} 秒，保持 2–8s 短平快金句节奏，自然对应约 {clip_min}–{clip_max} 个段），用真干货次级卖点/工艺实测做厚内容，严禁塞垃圾或复读凑时长。\n"
        f"{short_pool_note}"
        "\n【精简输出提速】`hook_reason` 限制 1 句简明摘要（≤35字），每个 section 的 `topic` ≤12字；`ordered_ids` 必须与各 section 的 `ids` 拼接一致，100% 来自下方干货池不重复。\n\n"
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
                       precheck_hints: list[dict[str, Any]] | None = None) -> str:
    low, high = target_seconds
    clip_min, clip_max = estimate_punchy_clip_range(target_seconds)
    main_product = wash2_result["main_product"]
    total_sec = float(wash2_result["total_seconds"])
    hook_sec = float(wash2_result["hook_seconds"])

    script_lines: list[str] = []
    for sec in wash2_result["sections"]:
        role = sec["role"]
        topic = sec.get("topic") or role
        sec_dur = sum(_clause_duration(pool_by_id[cid]) for cid in sec["ids"] if cid in pool_by_id)
        script_lines.append(f"--- [{role}] {topic}（{sec_dur:.1f}s） ---")
        for cid in sec["ids"]:
            clause = pool_by_id[cid]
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
            "\n【系统客观预检提示（逐条核实：若确实属于硬伤请精准修正；若结合语义实际没问题可放行）】：\n"
            + "\n".join(hint_lines) + "\n"
        )

    anti_collision_line = ""
    if used_hook_ids:
        anti_collision_line = f"- 若需替换开头，严禁使用同素材历史已用开头 ID：{used_hook_ids}。\n"

    points_line = "、".join(core_selling_points or []) or "（见成片上下文）"

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是一位极其挑剔的抖音女装真实买家兼合规终审监制，正在执行【三洗 · 观众终审把关】。\n"
        "请从头到尾连读下方二洗排好的成片台词（忽略 Whisper 同音错字，按主播清晰原声理解）。\n\n"
        f"【主商品】{main_product}\n"
        f"【核心卖点参考】{points_line}\n"
        f"【二洗成片概况】共 {len(wash2_result['ordered_ids'])} 句 / 总时长 {total_sec:.1f}s（开头 hook {hook_sec:.1f}s），"
        f"目标容错区间 {low:g}–{high:g}s。\n\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}"
        f"{precheck_block}\n"
        "【只查以下明确硬伤（其余细微瑕疵一律放行）】\n"
        "1. `compliance_violation`（P0 合规红线）：有无漏网的价格/报价/同音券/折扣/大牌谐音款号/广告法极限词？发现必须删除（绝不加品牌或价格锚点）！\n"
        "2. `bad_opening_connector` / `bad_opening`（P0 爆款真王炸 Hook 终审！）：\n"
        "   - **绝不因缺少字面品类词误杀真王炸 Hook**：观众第 0.1 秒看视频画面就认识品类，**严禁为了凑字面品类词把真王炸替换为平淡工艺句**！\n"
        "   - **硬禁承接残头句（P0 必改）**：开头首句严禁以「而且/但是/所以/因为/然后/这种/这个/那个/其实/就是/还有/包括」等残缺承接词开头！\n"
        "   - **封杀“伪 Hook”（发现必须替换！）**：平铺直叙的材质/版型说明书式陈述（如「我卫衣的料子里面做了德绒」「裤子是中低腰的」「大身做到的是50精纺羊毛」）属于正文卖点，不是爆款 Hook；尺码/挑色/直播串场答疑同样禁止做开头！必须替换为干货池中的 3 类真王炸 Hook（①强痛点/反差击穿 > ②情绪/场景画面冲击 > ③震撼视觉/稀缺/硬核实测）！\n"
        f"3. `overlong_segment`（P0 超长啰嗦段硬红线！）：合并后单段时长严禁 > 9.5 秒（理想 2–8 秒）！一旦预检提示指出某段 > 9.5s（或 ≥ 5 句且 > 8.5s），**注意：源时间轴紧邻的子句即使拆分到两个 section 仍会合并为同一超长段，必须实际删除该段内部的冗余铺垫/绕弯/复述子句才能压到 ≤ 8.5 秒**，只留最狠的 1–3 句刀锋金句，并从剩余干货池补入不重复的 2–7 秒高能实测/卖点段保住 {low:g}–{high:g}s！\n"
        "4. `bloated_or_live_filler`（段内废话/喊助理/报菜名）：删掉喊助理调度（来大衣给我一下）、互动口水（漂不漂亮宝贝）、绕弯铺垫（肯定是不多的对吧/一辈子只有那一个月/能明白吗）、连报 4 种以上内搭报菜名、洗护说明书、口误自纠、段首悬空指代。\n"
        "5. `truncated_sentence`：段尾半截残句优先用边界邻句补完或删除；同时避免为了省 1 秒跳过紧邻承接句造成断层（如 `[22]→[24]` 跳过 `[23]`）或留出 1.1s 无信息孤句。\n"
        f"6. `fragmented_or_disordered`：同讲解块（≤ 25s）倒序必须顺排；**{clip_min}–{clip_max} 个 2–8s 短平快金句段是理想节奏（不要误判过碎）**，仅当出现连续 ≥ 3 个 < 1.6s 无实质卖点的断头碎句才清理。\n"
        "7. `repetition`（主语词豁免 + 互补归拢 vs 车轱辘去重，0 误杀！）：\n"
        "   - 主商品品类/颜色主语词（如“红色/卫衣/大衣/半身裙/裤子”）在多句中出现讲不同维度时**100% 保留，绝不误删**！\n"
        "   - 对预检提醒的**跨段高频/分散非主语卖点词**（如德绒/蕾丝/微弹/领型/牛仔/过年），请严格按两条执行（绝不机械硬删！）：\n"
        "     ① 若这几句讲的是**不同维度/互补新信息**（如一句讲德绒不厚不显壮、一句讲德绒控温自发热），**全部保留并归拢到相邻区块一次讲透**（不要第 1 段讲一句、隔 40 秒第 13 段再蹦一句）；\n"
        f"     ② 只有**反复报词无新信息的车轱辘**（如连说 4 句“做了德绒/加了德绒/双面德绒”或 3 处都在说“配牛仔裤好看”）才删到只留最强 1 句，并从剩余池补入尚未覆盖的硬核维度保住 {low:g}–{high:g}s！\n"
        "8. `off_product_or_break`：串品或明显逻辑断层。\n\n"
        "【核心纪律与防撒谎门禁】\n"
        "- **严禁嘴上说改了却返回 `approved: true`**：只要你认为需要任何删改/替换/归拢，或存在任意未解决的 P0 硬伤（承接残头、`overlong_segment` > 9.5s、合规违规），**必须返回 `approved: false` 并完整输出修订后的 `revised_sections` 与 `revised_ordered_ids`**！\n"
        "- **确认零硬伤才原样放行**：仅当全部 P0/硬伤检查均为 0 时，返回 `approved: true`，`issues: []`，`revised_sections: []`，`revised_ordered_ids: []`，绝不为了改而改！\n"
        "- **有硬伤才精准修正并保住体量**：精准删改后若低于 "
        f"{low:g}s，从下方剩余干货池补入不重复的完整高价值卖点保住 {low:g}–{high:g}s 容错体量。\n"
        f"{anti_collision_line}"
        "- **精简解释提速**：`verdict_summary` 限制 1 句简明摘要（≤50字），每条 `issue.reason` ≤30字，每个 `topic` ≤12字。\n"
        "- `revised_ordered_ids` 必须与 `revised_sections` 各段 `ids` 拼接一致，所有 ID 必须 100% 来自「二洗成片」「剩余干货池」或「边界可补全下句」，严禁编造或重复。\n\n"
        f"【二洗排好的整段连读成片】：\n{script_text}\n"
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
    """专门针对三洗后仍 >10s 的个别超长段做聚焦段内削废，不重排全片，精准压至 <=8.5s 并可补短金句。"""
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
        if 1.8 <= _clause_duration(c) <= 7.5
    ][:30]
    rem_text = format_clauses_compact(short_remaining) if short_remaining else "（无可用短金句）"

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是抖音爆款女装切片精剪师，请对下方仍超过 10 秒的个别超长段做【聚焦段内削废】（不改动其他段落）。\n"
        f"【主商品】{main_product} | 【当前全片时长】{current_total_seconds:.1f}s | 【目标区间】{low:g}–{high:g}s\n\n"
        "【硬规则】\n"
        "1. 对每个超长段，在 `replacements` 输出 `clip_index` 和要保留的 `keep_ids`（必须是该段原有子句 ID 的子集，按原先后顺序）：\n"
        "   - 狠刀删掉段内的绕弯铺垫、科普水话、自我复述、喊助理调度或报菜名子句；\n"
        "   - 仅保留最狠的 1–3 句刀锋金句，使该段合并后时长严格控制在 **2.5–8.5 秒** 且语义完整不半截截断！\n"
        "2. 若削瘦后全片总时长会低于 "
        f"{low:g}s，请在 `replenish_ids` 从下方剩余池选入 1–4 句**与成片已有卖点绝不重复**的 2–7 秒高价值新维度短金句（如未覆盖的工艺/版型/保暖/抗起球/实测维度，严禁选已讲过的重复卖点）补回 {low:g}–{high:g}s 区间；若总时长仍 ≥ {low:g}s 则 `replenish_ids` 返回空数组 `[]`。\n"
        "3. 所有 ID 必须严格合规、来自下方原文，不编造、不重复；`reason` ≤ 20 字。\n\n"
        f"【需瘦身的超长段明细】：\n" + "\n\n".join(blocks) + "\n\n"
        f"【可选补时长短金句池（2–7s，不重复且合规）】：\n{rem_text}"
    )
