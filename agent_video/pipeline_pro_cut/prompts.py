# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）三洗漏斗（一洗全文粗捞 / 二洗导演精剪重排 / 三洗观众终审）Schema、文本格式化、分块与 Prompt。"""
from __future__ import annotations

from typing import Any

from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError
from .compliance import check_pro_cut_compliance

# --------------------------------------------------------------------- 常量配置

WASH1_SINGLE_PASS_MAX_CHARS = 28_000
WASH1_CHUNK_MAX_CHARS = 22_000
WASH1_CHUNK_OVERLAP_CLAUSES = 6
PAUSE_BREAK_SECONDS = 3.0

WASH1_POOL_TARGET_SECONDS = (150, 220)
MAX_HOOK_SECONDS = 6.0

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
    "missing_product_in_opening",
    "bad_opening",
    "truncated_sentence",
    "fragmented_or_disordered",
    "fluff_or_qa",
    "repetition",
    "off_product_or_break",
)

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
                       target_pool_seconds: tuple[int, int] = WASH1_POOL_TARGET_SECONDS) -> str:
    compact_text = format_clauses_compact(clauses)
    total_dur = round(sum(_clause_duration(c) for c in clauses), 1)
    if chunk_total > 1:
        low_s = max(50, round(target_pool_seconds[0] / chunk_total))
        high_s = max(80, round(target_pool_seconds[1] / chunk_total))
        chunk_note = (
            f"【超长场次分块说明】当前为全文第 {chunk_index + 1}/{chunk_total} 块"
            f"（共 {len(clauses)} 句 / {total_dur}s）。请在本块内捞出约 {low_s}–{high_s} 秒高价值讲货句子。\n"
        )
    else:
        low_s, high_s = target_pool_seconds
        chunk_note = (
            f"【全场口播概况】共 {len(clauses)} 句 / 约 {total_dur} 秒。"
            f"请捞出约 {low_s}–{high_s} 秒高价值讲货干货池（若有效讲货不足 {low_s} 秒则全部捞出，绝不凑垃圾）。\n"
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
        "驼绒→妥荣、强捻→强年、宋锦→送紧、精纺羊毛→惊访羊毛、羊仔纱→养子纱/羊子沙、臀围→屯围、压褶/鸭片→压片、10微米→10毂米。\n"
        "   - 请结合发音和上下文还原真实意思，**严禁因错别字漏杀王炸面料、珍稀原料、工艺或版型卖点**！\n"
        "2. **不因口头禅误杀真卖点**：句子含「姐妹们/宝贝/宝宝/家人们/看到了吗/真的/其实」时，只要在讲实质卖点，必须保留。\n"
        "3. **先提炼主商品与 3–5 个合规核心王炸卖点**：`core_selling_points` 全部聚焦面料/原料/工艺/版型/显瘦体感/耐穿价值，严禁包含任何大牌名、款号、价格或极限词。\n"
        "4. **成串保留完整语义段（约 150–220 秒干货池）**：主播连续多句讲透一个卖点时尽量整串保留，**特别注意保留结尾句把话说完，不要在句中半截截断**。\n"
        "5. **坚决剔除的垃圾**：挑色答疑/颜色对比、尺码/身高/体重/长短答疑（如“1米6以上穿长的159以下穿短的”）、场控闲聊/催单/看画面废话/串场白、主播口误自纠（如「不是宋锦不是蜀锦是宋锦」）、弹幕问答口水（如「都是一样的呀对呀」「怎么穿上去的拉链对…」）、洗护保养说明书（如「羊毛专用洗液、不机洗、干洗」）、段首悬空指代孤句（如「是同一种工艺的」「这个位置是整个断开」）、空泛夸赞、万能穿搭报菜名、串品句子，以及任何命中合规红线的句子。\n\n"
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
                       target_seconds: tuple[float, float],
                       *,
                       main_product: str = "",
                       core_selling_points: list[str] | None = None,
                       used_hook_ids: list[int] | None = None,
                       angle: str | None = None) -> str:
    low, high = target_seconds
    mid = round((low + high) / 2.0, 1)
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
        "【硬标准 1：P0 黄金前 5 秒必须亮出商品品类词 + 一眼炸场（最高优先级）】\n"
        "1. 第一个 section 必须是 `hook`（1–2 句，总时长控制在 3–5 秒，上限不超过 6 秒）。\n"
        "2. **P0 必含品类词**：前 1–2 句（前 5 秒内）**必须明确说出商品品类词**（如大衣/裙子/半身裙/马甲/外套/毛衣/裤子等，绝不让观众靠猜卖什么！）。\n"
        "3. **不靠大牌、不靠价格，也不拿纯面料参数平铺直叙当开头！** 必须「品类词 + 最强视觉反差/稀缺原料/显瘦痛点王炸」一秒抓人：\n"
        "   - 例：大衣可打「会发光的皇室婴驼大衣 / 零下30度都不冷的大衣」；\n"
        "   - 半身裙可打「这条裙子比较显没有肚子 / 显瘦遮小肚子A字半身裙」；马甲可打「小A版型非常遮小腹的国风宋锦马甲」。\n"
        "4. **按品类自动选最炸钩子**（不硬锁“身材痛点”），一切以本品最强合规杀伤力为准。\n"
        "5. **绝对禁止的烂开头**：不含品类词的平淡参数句、直播间串场白（如「没有买双排扣的可以看一下这一件」）、大牌名/款号/价格报价、尺码身高答疑、挑色对比、寒暄废话、无主语残句。\n\n"
        "【硬标准 2：方案 B 带货主线 + 严禁同块倒序 + 彻底消灭残句与碎段】\n"
        "1. 主线：**含品类词王炸开头 (`hook`) → 核心卖点 1（讲透）→ 核心卖点 2（讲透）→ 核心卖点 3 / 工艺实测 (`proof`) / 高质感收口（绝不强塞价格/洗护/催拍/五段模板）**。\n"
        "2. **严禁同讲解块倒序乱拆**：源时间相距 ≤ 25 秒、属于同一讲解段的句子，**必须严格保持原始时间先后顺序**，绝不允许倒序（如绝不把 552→553 倒排成 553→552，也不把 403→404→405 拆成 404-405→其他→403）！\n"
        "3. **多维度立体覆盖 + 严禁跨段复读单卖点**：围绕上方全部核心王炸卖点（通常 4–5 个维度：原料/工艺/版型/硬核实测如保暖抗起球不粘毛不刮手改版次数/耐穿场景），**优先把不同维度讲全**！同一细分卖点（如同一参数对比或同一工艺原理），**全片（哪怕不相邻）只保留讲得最透、最顺口的那 1 处（单细分卖点总时长建议 ≤ 20–25 秒）**，把省出的篇幅留给尚未覆盖的高价值卖点与硬核实测证明！\n"
        "4. **扎实节奏（8–16 段）与去准废话**：整条 80–100s 成片优先控制在 **8–16 个扎实完整的卖点段**，每个卖点用连续完整原句讲透；**严禁末尾为凑秒数堆砌 4 个以上 1–2 秒不相关碎句**；坚决剔除洗护保养说明书（专用洗液/不机洗/干洗）、口误自纠（不是X不是Y是X）、弹幕问答口水（一样的呀对呀）、段首悬空指代（是同一种…/这个位置…）和 1 秒孤立碎句！\n"
        "5. **彻底消灭半截残句 (`truncated_sentence`)**：每个自然段末尾必须是语义完整的陈述句或反问句！严禁在连词/介词/未完宾语处半路截断。\n\n"
        "【硬标准 3：80–100s 高密度容错体量】\n"
        f"- 目标总时长：**{low:g}–{high:g} 秒**（理想约 {mid:g} 秒），用真干货次级卖点/工艺实测做厚内容，严禁塞垃圾或复读凑时长。\n"
        f"{short_pool_note}"
        "\n【精简输出提速】`hook_reason` 限制 1 句简明摘要（≤35字），每个 section 的 `topic` ≤12字；`ordered_ids` 必须与各 section 的 `ids` 拼接一致，100% 来自下方干货池不重复。\n\n"
        f"【一洗高价值干货池】：\n{pool_text}"
    )


# ------------------------------------------------------------------ 三洗 Prompt


def build_wash3_prompt(wash2_result: dict[str, Any],
                       pool_by_id: dict[int, dict[str, Any]],
                       remaining_pool: list[dict[str, Any]],
                       target_seconds: tuple[float, float],
                       *,
                       core_selling_points: list[str] | None = None,
                       used_hook_ids: list[int] | None = None,
                       boundary_completions: list[dict[str, Any]] | None = None,
                       precheck_hints: list[dict[str, Any]] | None = None) -> str:
    low, high = target_seconds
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
        "2. `missing_product_in_opening`（P0 开头必须亮品类词）：前 5 秒（Hook 1–2 句）有没有明确说出商品品类词（大衣/裙子/半身裙/马甲等）？若前 5 秒没亮品类词且干货池中有含品类词的强钩子句，**必须替换或补入含品类词的合规王炸开头**！\n"
        "3. `bad_opening`（开头抓人度硬伤）：开头是否平淡参数流水账、直播间串场白、尺码/挑色答疑或无主语残句？若是则替换为自带视觉/稀缺/痛点反差的合规强开头。\n"
        "4. `truncated_sentence`（半截残句）：自然段末尾是否在宾语/从句/连词处截断？优先用「边界可补全下句」补完，否则删除残句。\n"
        "5. `fragmented_or_disordered`（同块倒序或结尾碎段堆砌）：同一讲解段（源时间差 ≤ 25s）是否被倒序乱排？或全片过碎（>18 段）/ 结尾堆砌 4 个以上 1–2 秒分散碎句？若是请顺排或替换为 1–2 段扎实完整卖点（目标 8–16 段）。\n"
        "6. `fluff_or_qa`（准废话）：主播口误自纠（不是X不是Y是X）、弹幕答疑口水（一样的呀对呀）、洗护保养说明（专用洗液/不机洗/干洗）、段首悬空指代（是同一种…/这个位置…）、1 秒孤立碎句、挑色/尺码答疑、空泛夸赞。\n"
        "7. `repetition`（全片跨段单卖点复读，重点检查！）：不仅查相邻复读，更要查**全片非相邻段落**是否反复讲同一细分卖点（例如同一参数对比/同一工艺原理出现 ≥ 2–3 处或累计 > 25–28 秒）！若存在跨段复读，**只保留讲得最透的 1 处**，删掉其余重复段，并从下方「一洗剩余干货池」补入尚未覆盖的高价值卖点维度（如保暖、抗起球、不粘毛、不刮手、改版实测、工艺版型等），保住 80–100s 多维度立体覆盖！\n"
        "8. `off_product_or_break`：串品或明显逻辑断层。\n\n"
        "【核心纪律与提速要求】\n"
        "- **无明确硬伤直接原样放行！** 返回 `approved: true`，`issues: []`，`revised_sections: []`，`revised_ordered_ids: []`，绝不为了改而改！\n"
        "- **有硬伤才精准修正并保住体量**：精准删改后若低于 "
        f"{low:g}s，从下方剩余干货池补入不重复的完整高价值卖点保住 {low:g}–{high:g}s 容错体量。\n"
        f"{anti_collision_line}"
        "- **精简解释提速**：`verdict_summary` 限制 1 句简明摘要（≤50字），每条 `issue.reason` ≤30字，每个 `topic` ≤12字。\n"
        "- `revised_ordered_ids` 必须与 `revised_sections` 各段 `ids` 拼接一致，所有 ID 必须 100% 来自「二洗成片」「剩余干货池」或「边界可补全下句」，严禁编造或重复。\n\n"
        f"【二洗排好的整段连读成片】：\n{script_text}\n"
        f"{completion_block}\n"
        f"【一洗剩余高价值干货池（共 {len(remaining_pool)} 句 / {remaining_dur:.1f}s，仅替换/补时长时取用）】：\n{remaining_text}"
    )
