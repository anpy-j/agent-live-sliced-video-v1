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
NATURAL_BLOCK_GAP_SECONDS = 3.5
MAX_HOOK_SECONDS = 7.0
BREATH_COMP_LOW_ADD = 0.0
BREATH_COMP_HIGH_ADD = 4.0


def resolve_selection_target(target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET,
                             *,
                             pool_seconds: float | None = None) -> tuple[float, float, bool]:
    """计算气口/口头词精修余量后的原始选句弹性区间（绝不强抬下限，仅在池子充足时给上限留轻微气口余量）。"""
    low = min(float(target_seconds[0]), float(target_seconds[1]))
    high = max(float(target_seconds[0]), float(target_seconds[1]))
    if pool_seconds is not None and float(pool_seconds) >= high + 8.0:
        return (round(low + BREATH_COMP_LOW_ADD, 1), round(high + BREATH_COMP_HIGH_ADD, 1), True)
    return (round(low, 1), round(high, 1), False)


def resolve_wash1_pool_target(target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET) -> tuple[int, int]:
    """按成片时长上限计算一洗干货池弹性建议上限区间（默认 55–120s → 最多捞至 160–200s，不设硬下限强凑）。"""
    low_target, high_target = float(target_seconds[0]), float(target_seconds[1])
    effective_max = max(low_target, high_target)
    pool_soft = max(100, int(round(effective_max * 1.33)))
    pool_cap = max(pool_soft + 40, int(round(effective_max * 1.67)))
    return (pool_soft, pool_cap)


def estimate_punchy_clip_range(target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET) -> tuple[int, int]:
    """按 2–8s 短平快金句节奏估算目标片长对应的理想合并段数区间（如 55–120s → 10–32 段）。"""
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
    "too_many_segments",
    "bad_section_structure",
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


def format_clauses_by_time_blocks(clauses: list[dict[str, Any]],
                                  *,
                                  block_gap: float = NATURAL_BLOCK_GAP_SECONDS,
                                  used_clause_ids: set[int] | list[int] | None = None) -> str:
    """将候选子句按自然源时间轴聚类（间隔 <= block_gap 归同块），可选标注 [历史已用] vs [新]。"""
    if not clauses:
        return ""
    ordered = sorted(clauses, key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])))
    blocks: list[list[dict[str, Any]]] = []
    for clause in ordered:
        if blocks and (float(clause["start"]) - float(blocks[-1][-1]["end"])) <= block_gap + 1e-9:
            blocks[-1].append(clause)
        else:
            blocks.append([clause])

    used_set = {int(x) for x in used_clause_ids} if used_clause_ids else set()
    show_tags = bool(used_set)
    out_blocks: list[str] = []
    for block in blocks:
        b_start = float(block[0]["start"])
        b_end = float(block[-1]["end"])
        b_dur = sum(_clause_duration(c) for c in block)
        lines = [
            f"【自然语段块 @ {_format_mmss(b_start)}-{_format_mmss(b_end)}】（共 {len(block)} 句 / {b_dur:.1f}s）"
        ]
        for clause in block:
            cid = int(clause["id"])
            dur = _clause_duration(clause)
            text = str(clause.get("text") or "").strip()
            if show_tags:
                tag = "[历史已用]" if cid in used_set else "[新]"
                lines.append(f"[{cid}|{dur:.1f}s] {tag} {text}")
            else:
                lines.append(f"[{cid}|{dur:.1f}s] {text}")
        out_blocks.append("\n".join(lines))
    return "\n\n".join(out_blocks)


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
        low_s = max(40, round(pool_low / chunk_total))
        high_s = max(60, round(pool_high / chunk_total))
        chunk_note = (
            f"【超长场次分块说明】当前为全文第 {chunk_index + 1}/{chunk_total} 块"
            f"（共 {len(clauses)} 句 / {total_dur}s）。请在本块内最多捞至约 {low_s}–{high_s} 秒高价值讲货句子（上限封顶、不设硬下限："
            "若本块不重复的真干货少于此数则宁缺毋滥、只留真干货，绝不塞水话或反复车轱辘凑数）。\n"
        )
    else:
        chunk_note = (
            f"【全场口播概况】共 {len(clauses)} 句 / 约 {total_dur} 秒。"
            f"请按弹性上限原则捞出高价值讲货干货池，**最多捞至约 {pool_low}–{pool_high} 秒，不设硬下限**"
            f"（若源素材不重复的真干货只有 50–100 秒甚至不足 {target_min:g} 秒，则宁缺毋滥、只保留全部真干货，绝不塞水话或重复凑池子）。\n"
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
        "驼绒→妥荣、强捻→强年、宋锦→送紧、真丝→全真寺/真寺、桑蚕丝→桑材斯/桑残丝、精纺羊毛→惊访羊毛、羊仔纱→养子纱/羊子沙、"
        "仿貂绒→仿雕荣、臀围→屯围、压褶/鸭片→压片、10微米→10毂米、卫衣→位移/唯一、德绒→得容/德荣/短容、加绒→家容/加荣、蕾丝→雷丝/雷斯。\n"
        "   - 请结合发音和上下文还原真实意思，**严禁因错别字漏杀王炸 Hook、王炸面料、成分配比、纹样、珍稀原料、工艺或版型卖点**！\n"
        "2. **务必完整捞出 3 类真王炸 Hook 候选 + 情绪/场景/文化心智种草金句（绝不误杀！）**：\n"
        "   - 观众第 0.1 秒看画面就知道品类，以下自带停滑与转化力的句子是最高优先级干货，必须捞进干货池：\n"
        "     ① **强痛点/反差击穿**（如怕显老/怕显胖/怕显矮/怕冷/难买到高级款的反差击穿：「红色的想买到一件高级且好看的真的很少，但这一件完全可以」「这条裙子显没有肚子」「我肚子大穿上去都显瘦」）；\n"
        "     ② **情绪/场景/文化心智种草**（如节日/换季为何要穿贵气显气质、穿搭仪式感与传统寓意、真实买家抢穿/好评反馈：「这件红衣服我怕你买回去你女儿给你抢着穿」「买了一件能穿20年」「过年/重要场合为什么要穿体面华丽」）；\n"
        "     ③ **震撼视觉/稀缺/硬核实测**（如「会发光的皇室婴驼大衣」「这款是红色卫衣(位移)里面真算天花板了」「如果蕾丝有等级，我这一件给到夯」「零下30度去哈尔滨都不冷」）。\n"
        "3. **不因口头禅误杀真卖点**：句子含「姐妹们/宝贝/宝宝/家人们/看到了吗/真的/其实」时，只要句中在讲实质卖点/情绪种草/工艺细节，必须保留。\n"
        "4. **先提炼主商品与 3–5 个合规核心王炸卖点**：`core_selling_points` 全部聚焦面料/原料/纹样/工艺/版型/显瘦体感/耐穿或场景价值，严禁包含任何大牌名、款号、价格或极限词。\n"
        f"5. **连贯小段池导向（弹性上限约 {pool_low}–{pool_high} 秒，宁缺毋滥、严禁为撑大池子灌水！）**：\n"
        "   - 选中一个核心卖点时，请尽量**顺带保留紧邻的 2–4 句完整讲解（小串 4–8 秒、绝不超 9.5 秒）**，不要每隔 2 分钟只抠 1 句 1.5–2s 的孤立残句；同时狠刀跳过中间绕弯废话和长独白，不要捞 `< 1.8s` 孤立无意义碎感叹句，确保留下的句子连贯可读。\n"
        "   - 务必重点捞回高促单硬核实测与穿搭句：保暖温标（如零下30-40度）、穿一年不起球、不粘毛顺滑实测、混搭/叠穿质感、细节工艺、显瘦遮小腹/藏胯等！\n"
        "6. **坚决封杀以下空泛水话、重复车轱辘、直播调度/尺码自报与库存售罄废话**：\n"
        "   - ❌ **空泛夸赞与纯氛围水话**：没有具体面料/工艺/版型/体感依据的纯情绪空夸与凑字氛围句（如只泛泛说「真的很漂亮」「极其高级」「走到你心里」「有氛围感好不好」却不讲具体原因）；\n"
        "   - ❌ **直播间老客暖场与互动水话**：脱离商品干货的暖场提问、问老客是否收到、催观众自己感受、拉家常式互动口水；\n"
        "   - ❌ **同卖点反复车轱辘**：主播在长直播里把同一个卖点换句式讲 5–10 遍时，只保留讲得最透、信息密度最高、表达最顺的 1–2 处代表段，其余高度同义复述果断跳过，绝不为了凑时长把同一卖点反复捞进池子；\n"
        "   - ❌ 直播间现场调度/元话术/催拍库存售罄（如「再给你穿一下反面」「来大衣给我一下」「给我拿一下」「我先说一遍啊」「看到了吗」独立无信息句、「卖完/卖网子/没货了/余量/上链接/最后几件/快去拍/领券/换账号」、串场白）；\n"
        "   - ❌ 尺码自报与挑色/身高答疑（如「我穿的是S的」「拍M码」「1米6以上穿长的」；注意放行真实商品参数如「1米5几小个子友好」「90几不超100厘米」「70桑蚕丝」「零下30度」）；\n"
        "   - ❌ 绕弯科普/废话铺垫（如「肯定是不多的对吧」「有白的灰的还有黄的它长的还有黄的」「一辈子只有那一个月」）；\n"
        "   - ❌ 段内自我复述/纯口水填充（如「我跟你说…能明白吗」「所以它这么亮所以它这么亮」「我觉得」「对吧」）；\n"
        "   - ❌ 报菜名式堆砌（连续列举 4 种以上「搭毛衫搭毛衣搭T恤搭长袖搭衬衫搭短袖…」）；\n"
        "   - ❌ 挑色/尺码/身高答疑（如「1米6以上穿长的」）、口误自纠（不是X不是Y是X）、弹幕问答口水（一样的呀对呀）、洗护保养说明（专用洗液/不机洗/干洗）、段首悬空指代（是同一种…/这个位置…）、串品句，以及任何合规红线句。\n\n"
        "【输出要求】`selected_ids` 按原文时间顺序输出且 100% 来自下方 `[id|...]`；`summary` 限制 1 句简明摘要（≤40字）。\n\n"
        f"【S2 合规口播全文】：\n{compact_text}"
    )


def build_wash1_refill_prompt(remaining_clauses: list[dict[str, Any]],
                              *,
                              main_product: str,
                              core_selling_points: list[str] | None = None,
                              current_pool_seconds: float,
                              needed_seconds: float) -> str:
    """低召回自动补捞 Prompt：仅扫描首轮未选中的 S2 合规子句，补回被误杀的情绪/场景/面料/工艺/穿搭金句。"""
    compact_text = format_clauses_compact(remaining_clauses)
    rem_dur = round(sum(_clause_duration(c) for c in remaining_clauses), 1)
    points_line = "、".join(core_selling_points or []) or "（按商品核心卖点补全）"
    need_low = max(30, int(round(needed_seconds * 0.75)))
    need_high = max(need_low + 30, int(round(needed_seconds * 1.2)))
    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是顶级抖音女装带货视频剪辑总监，正在执行【一洗 · 低召回补捞】。\n"
        f"首轮粗捞偏严（当前仅捞出 {current_pool_seconds:.1f}s），下方是首轮**尚未入选**的 S2 合规口播句子"
        f"（共 {len(remaining_clauses)} 句 / {rem_dur}s）。\n"
        f"请围绕主商品「{main_product}」（已有卖点：{points_line}），从中精准补捞约 **{need_low}–{need_high} 秒**被首轮误杀的真干货！\n\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}\n"
        "【重点补捞以下 4 类高转化真干货（严禁因 Whisper 同音错字漏杀！）】\n"
        "1. **情绪/场景/文化心智种草金句**：节日/重要场合/换季为何要穿体面贵气、戳中怕显老/怕显胖/怕冷痛点的反差金句、穿搭仪式感与寓意；\n"
        "2. **带同音错字的面料/成分/纹样/工艺句**：如真丝/桑蚕丝/宋锦/羊毛/金线/提花/刺绣/双面工艺/细节做工（结合读音还原真实含义）；\n"
        "3. **版型上身效果与混搭穿搭金句**：显瘦、遮肚子、不压身高、宽松挺括、风格混搭叠穿、实测耐穿效果；\n"
        "4. **连贯承接句**：把同一讲解块里能让意思更完整、有代入感的紧邻好句一起补回。\n\n"
        "【严禁补入的垃圾】\n"
        "- ❌ 直播间现场调度/催拍（如「再给你穿一下反面」「给我拿一下」「我先说一遍啊」「看到了吗」独立句、上链接/余量/最后几件/快去拍/领券/换账号）；\n"
        "- ❌ 尺码/挑色/身高答疑、洗护说明、口误自纠、串品句，以及任何合规红线句。\n\n"
        f"【输出要求】`main_product` 保持「{main_product}」，`selected_ids` 100% 来自下方 `[id|...]` 按原文时间序输出；`summary` ≤40字。\n\n"
        f"【首轮未入选的 S2 合规候选句】：\n{compact_text}"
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
                       used_clause_ids: list[int] | None = None,
                       angle: str | None = None) -> str:
    low, high = min(float(target_seconds[0]), float(target_seconds[1])), max(float(target_seconds[0]), float(target_seconds[1]))
    pool_dur = round(sum(_clause_duration(c) for c in pool_clauses), 1)
    sel_low, sel_high, comp_applied = resolve_selection_target((low, high), pool_seconds=pool_dur)
    sel_mid = round((sel_low + sel_high) / 2.0, 1)

    pool_by_id = {int(c["id"]): c for c in pool_clauses}
    used_clause_set = {int(x) for x in (used_clause_ids or []) if int(x) in pool_by_id}
    fresh_dur = round(sum(_clause_duration(c) for cid, c in pool_by_id.items() if cid not in used_clause_set), 1)
    active_used_clauses = used_clause_set if (used_clause_set and fresh_dur >= low * 0.65 - 1e-6) else set()
    pool_text = format_clauses_by_time_blocks(
        pool_clauses,
        block_gap=NATURAL_BLOCK_GAP_SECONDS,
        used_clause_ids=active_used_clauses if active_used_clauses else None,
    )

    points = [p for p in (core_selling_points or []) if str(p).strip()]
    points_block = (
        "\n".join(f"  {idx + 1}. {pt}" for idx, pt in enumerate(points))
        if points else "  （请从下方自然语段块提炼本品 3–4 个最打动下单的核心大卖点）"
    )
    product_line = (
        f"【唯一主商品】{main_product}（`main_product` 请用合规纯品名，严禁带大牌名/款号，严禁串品）\n"
        if main_product else "【唯一主商品】请用合规纯品名输出 `main_product`，严禁串品。\n"
    )

    anti_collision_block = ""
    if used_hook_ids or active_used_clauses:
        hook_lines: list[str] = []
        if used_hook_ids:
            id_list = ", ".join(str(x) for x in used_hook_ids)
            used_snippets = [
                f"[{uid}]{str(pool_by_id[uid].get('text') or '').strip()[:22]}"
                for uid in used_hook_ids if uid in pool_by_id
            ]
            snippet_line = f"（已用开头参考：{' / '.join(used_snippets[:4])}）" if used_snippets else ""
            hook_lines.append(f"- 以下子句 ID 已在同素材历史成片开头使用过：[{id_list}]{snippet_line}。")
            hook_lines.append(
                "- 本轮 `hook` **严禁复用上述 ID**，必须**换一条全新的高吸引力种草切入角度**"
                "（如上一剪走痛点反差，本轮优先改走情绪画面冲击或视觉/面料工艺震撼；反之亦然）！"
            )
        if active_used_clauses:
            hook_lines.append(
                f"- 下方候选已用 `[历史已用]` / `[新]` 明确标出（未用新素材共 {fresh_dur:.1f}s）："
                "**请优先选用 `[新]` 卖点块，尽量将与上一版正文重合压到 50% 以下**（仅在池子不足时才复用最核心不可替代的卖点句），严禁只换开头其余照搬！"
            )
        else:
            hook_lines.append("- 请同步重排正文 3–4 个核心卖点的主次顺序与选句侧重，严禁只换第一句其余照搬！")
        anti_collision_block = "\n【同素材多剪差异化硬要求（两条都要能打！）】\n" + "\n".join(hook_lines) + "\n"

    angle_block = ""
    if angle and str(angle).strip():
        angle_block = f"\n【本轮指定切入方向】{str(angle).strip()}（请优先围绕该方向挑选合规王炸开头与起承转合主线）\n"

    short_pool_note = (
        f"- **宁缺毋滥铁律（全局生效，最高时长原则！）**：**{high:g} 秒是上限封顶、绝非必须凑满的指标**，不硬凑下限！"
        "干货有多少就出多少秒（哪怕 55–80 秒，干净高密度远胜 120 秒灌水）；**同一核心卖点只讲最狠的 1 遍**，"
        "严禁为了凑时长重复车轱辘，或保留空泛夸赞、直播间老客暖场、纯氛围口水句！\n"
    )
    if pool_dur < low:
        short_pool_note += (
            f"- 注意：当前干货池总长仅 {pool_dur:.1f}s，低于建议参考下限 {low:g}s；"
            "请严格只输出高价值真干货，绝不重复拼凑或塞垃圾！\n"
        )

    duration_guide = (
        f"- 终片弹性时长：**上限封顶 {high:g} 秒**（建议弹性参考 **{low:g}–{high:g} 秒**，计入气口精修余量原始选句请控制在 **{sel_low:g}–{sel_high:g} 秒** 以内、绝不超 {sel_high:g} 秒），"
        "核心卖点讲透即收口，绝不为凑满上限或下限而注水复读。\n"
        if comp_applied
        else f"- 终片弹性时长：**上限封顶 {high:g} 秒**（建议弹性参考 **{low:g}–{high:g} 秒**），核心卖点讲透即收口，绝不为凑时长而注水复读。\n"
    )

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是百万粉抖音女装带货短视频金牌导演，正在执行【二洗 · 起承转合种草精剪】。\n"
        "下方是一洗捞出的合规干货池，已按自然源时间轴聚类为多个 `【自然语段块 @ MM:SS-MM:SS】`（同块内均为连续讲解）。\n"
        "请忽略 Whisper 中文同音错字，按主播清晰原声语义编排！\n\n"
        f"{product_line}"
        f"【核心卖点参考】\n{points_block}\n"
        f"【当前干货池体量】{len(pool_clauses)} 句 / 共 {pool_dur:.1f} 秒\n"
        f"{anti_collision_block}"
        f"{angle_block}\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}\n"
        "【核心编导结构：一条「起 → 承 → 转 → 合」种草主线（聚焦 3–4 个大卖点、上限 ≤ 22 个扎实连贯播放段）】\n"
        "- **消灭碎片化东一句西一句**：优先挑 3.5–8.5 秒完整自然语段块（同块顺挑 2–4 句连贯金句），全片聚焦 **8–22 个扎实连贯播放段（按真干货体量自然收口，绝不为凑段数灌水，严禁堆到 28–36 个碎段！）**，彻底消灭跨 20 多个时间点乱跳！\n"
        "1. **起（`hook` 区块，严格只放开篇 1–2 个王炸抓手播放段，总时长严格 3–10 秒）**：挑全片最能让人 3 秒停滑的强痛点/反差/悬念/情绪王炸（不硬锁“身材痛点”，也不强制前 5 秒字面出现品类词）。\n"
        "   - 优先顺序：① 强痛点/反差击穿（如怕显老/怕显胖/难买高级款反差） > ② 情绪/场景画面冲击（如抢着穿/穿20年/节日贵气仪式感） > ③ 视觉稀缺/硬核实测（如会发光/零下30度不冷）。\n"
        "   - ❌ **严禁把 20–30 秒全塞进 `hook`**：`hook` 区块只留开篇 1–2 个播放段（3–10s），后面紧接的卖点展开必须归入 `selling_point`/`scene`/`proof` 区块！\n"
        "   - ❌ **严禁伪 Hook、弱开头与残头**：禁止平铺直叙的材质/版型说明书式陈述（这类放正文！）；"
        "禁止首句以「而且/但是/所以/因为/然后/这种/这个/那个/其实/就是/还有/包括」残头开头；"
        "禁止 `<2.3s` 缺主语悬空反问（如「一下子就不老了是不是啊」）与平淡泛指句（如「这是你…穿的东西」）；禁止尺码自报/库存售罄/直播串场白。\n"
        "2. **承（紧接 Hook 的第 2 段，归入正文 `selling_point`/`scene`，绝不跳题！）**：观众听完 Hook 刚产生好奇，**第 2 段必须直接紧扣 Hook 往下解释原因、放大痛点或亮出直观证据**，"
        "与 Hook 共同组成 10–15 秒强钩子开篇！严禁第 1 段讲 A 话题、第 2 段突兀跳到无关 B 话题。\n"
        "3. **转（3–4 个核心卖点区块，块内连贯推进、单一卖点一次讲透）**：只挑最打动女装买家下单的 3–4 个大卖点（如：颜值色感/氛围质感 → 核心面料/珍稀工艺 → 版型剪裁/上身显瘦效果 → 实穿对比/细节证明）。\n"
        "   - **块内连贯取材铁律**：每个卖点区块优先从 1–2 个最饱满的 `【自然语段块】` 顺着挑 2–4 句连贯金句；**单一核心卖点只在所属区块一次讲透**，禁止同一卖点（如保暖、双面穿、母女共穿、德绒）在不同段落重复讲 3 次，严禁同块内倒序！\n"
        "   - **去重不误杀新卖点维度**：去重只删「意思完全重复、没有新信息增量」的同义车轱辘复读；只要某句话带有成片尚未覆盖的新卖点维度（如原料级别、穿着体感/轻重、适配人群、新工艺细节等），严禁仅因句中顺带提到一个已出现过的词就把整句按复读删掉；特别当干货池偏瘦或成片偏短（如 <60s）时，优先守住每个全片唯一的独立卖点，宁删纯水话、绝不误杀唯一卖点。\n"
        "4. **合（`cta` 区块必须在全片最后一个 section，只放 1–2 个收口金句播放段，总时长 3–12 秒）**：用具体穿上身的场景画面、穿搭质感或耐穿情绪金句自然收口；**严禁把 30 秒正文塞进 `cta`，也严禁在 `cta` 后面再挂普通面料/卖点段！**\n\n"
        "【两条硬底线（绝对不可突破！）】\n"
        "1. **绝不出现长片段（合并单段严格 ≤ 9.5 秒，理想 3.5–8.5 秒）**：\n"
        "   - 源时间轴紧邻（间隔 ≤ 1s）的连续选中子句会自然合并为一个播放段！任一合并播放段**绝对禁止 > 9.5 秒**（绝不退回 12–22 秒直播唠嗑长独白）！\n"
        "   - 遇到长讲解块必须删掉绕弯科普铺垫、自我复述口水、直播调度（「再给你穿一下反面」「来大衣给我一下」「我先说一遍啊」）、4+报菜名和洗护说明，只留最狠的 2–3 句刀锋金句。\n"
        "2. **杜绝 `< 1.8s` 无意义孤立碎句与突兀断层**：\n"
        "   - 不选孤立的 `< 1.8s` 残碎感叹/过渡句（如「正肩必须正肩」「它是仿雕荣看到了吗」）；不无故跳过紧邻承接的半句话制造断层，每段末尾必须语义完整不半截截断。\n\n"
        "【目标片长与输出要求】\n"
        f"{duration_guide}"
        f"{short_pool_note}"
        "- `hook_reason` ≤35字，每个 section 的 `topic` ≤12字；`ordered_ids` 必须与各 section 的 `ids` 拼接一致，100% 来自下方干货池且不重复。\n\n"
        f"【一洗自然语段块干货池】：\n{pool_text}"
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
    low, high = min(float(target_seconds[0]), float(target_seconds[1])), max(float(target_seconds[0]), float(target_seconds[1]))
    pool_total_sec = sum(_clause_duration(c) for c in pool_by_id.values())
    sel_low, sel_high, comp_applied = resolve_selection_target((low, high), pool_seconds=pool_total_sec)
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

    target_desc = (
        f"终片上限封顶 {high:g}s（建议弹性 {low:g}–{high:g}s，计入气口余量原始选句上限 {sel_high:g}s；干货有多少出多少，绝不硬凑下限）"
        if comp_applied else f"终片上限封顶 {high:g}s（建议弹性 {low:g}–{high:g}s；干货有多少出多少，绝不硬凑下限）"
    )
    min_viable_floor = min(35, max(25, int(round(low * 0.65))))

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是极其挑剔的抖音女装买家连读试听官兼合规终审监制，正在执行【三洗 · 连读试听终审】。\n"
        "下方已按**真实合并播放段**展示二洗成片（含每段合并后时长与源时间戳），请像真实刷抖音买家一样从播放段 #1 一口气连读到尾（忽略 Whisper 同音错字，按主播原声理解）。\n\n"
        f"【主商品】{main_product}\n"
        f"【核心卖点参考】{points_line}\n"
        f"【二洗成片概况】共 {len(ordered_ids)} 句 / 合并为 {len(merged_groups)} 个播放段 / 总时长 {total_sec:.1f}s（开头 hook {hook_sec:.1f}s），"
        f"{target_desc}。\n\n"
        f"{_DOUYIN_COMPLIANCE_BLOCK}"
        f"{precheck_block}\n"
        "【只做以下 4 项精准把关（简明直接，绝不为了改而改）】\n"
        "1. **前 10 秒吸引力、承接与 `hook`/`cta` 区块边界**（`bad_opening_connector` / `bad_opening` / `bad_section_structure`）：\n"
        "   - 播放段 #1 够不够炸？绝不因缺字面品类词误杀真王炸；但首句命中承接残头、直播串场、说明书式伪 Hook、`<2.3s` 缺主语悬空反问或平淡泛指句属 P0 必改！\n"
        "   - **播放段 #2 有没有顺着 #1 往下接**？没接住必须立刻换成紧扣 #1 往下解释或放大痛点的顺接句！\n"
        "   - **`hook` 与 `cta` 边界铁律**：`hook` 区块只放开篇 1–2 个抓手播放段（3–10s，绝不塞 20–30s）；`cta` 必须在全片最后一个 section 且只放 1–2 个收口金句播放段（3–12s），绝不把正文塞进 `cta` 或在 `cta` 后面挂面料段！\n"
        "2. **结构顺滑度、严删车轱辘复读与段数控制**（`too_many_segments` / `fragmented_or_disordered` / `repetition` / `off_product_or_break`）：\n"
        "   - 若全片超过 24 个播放段（或均长 <4.2s 且 >22 段），属 P0 过碎：请删除零碎 1–2s 孤句或整合为更完整的 4–8.5s 连贯语段，压回 **≤ 22 个扎实连贯段**！\n"
        "   - 从 #1 连读到尾，凡出现「突然换频道、同一核心卖点散落多处反复车轱辘、相邻/近邻几乎复述同一卖点」的段落：**同一卖点只留讲得最狠的 1 遍，其余同义复读直接狠删（不要只换个位置合并成一个大 section 却不删重复！）**；不同维度则归拢到相邻区块一次讲透，同 section 内 ≤12s 倒序必须顺排。\n"
        "   - **去重不误杀新卖点维度**：去重只删「意思完全重复、没有新信息增量」的同义车轱辘复读；只要某句话带有成片尚未覆盖的新卖点维度（如原料级别、穿着体感/轻重、适配人群、新工艺细节等），严禁仅因句中顺带提到一个已出现过的词就把整句按复读删掉；特别当干货池偏瘦或成片偏短（如 <60s）时，优先守住每个全片唯一的独立卖点，宁删纯水话、绝不误杀唯一卖点；主语词（品类/颜色）多句出现 100% 保留。\n"
        "3. **严禁长片段、微碎段、空泛口水/暖场、尺码库存与直播调度**（`overlong_segment` / `bloated_or_live_filler` / `fluff_or_qa` / `truncated_sentence`）：\n"
        "   - **凡合并播放段 > 9.5 秒**（带 `⚠超9.5s硬红线`），**必须实际删除段内**铺垫/绕弯/复述子句压到 **≤ 8.5s**（紧邻源子句即使拆到两个 section 仍会合并，不能只拆 section 而不删句！）。\n"
        "   - **狠删空泛水话、弱孤立微碎段与直播调度/尺码库存**：弱口水/无卖点/残缺的 `<= 1.45s` 或 `>= 2` 个 `< 1.8s` 孤立碎段直接删除（意思完整的独立强促单短金句可放行保留，绝不机械误杀唯一卖点）；狠删空泛夸赞（只说好看/高级/有氛围却无依据）、直播间老客暖场提问、尺码自报（「我穿的是S的」「M码」）、库存售罄（「卖完/卖网子/没货了/最后几件/余量」）、直播调度/元话术（「再给你穿一下反面」「给我拿一下」「我先说一遍啊」「看到了吗」独立句）、报菜名、洗护说明、口误自纠与半截残句。\n"
        "4. **合规与弹性时长（宁缺毋滥，严禁为凑时长补水话！）**（`compliance_violation`）：\n"
        f"   - 保持 0 价格/券/大牌/极限词违规；**{high:g}s 为上限封顶、绝不硬凑下限**（删掉废话和复读后落到 55–85s 干净高密度完全正常且更优！）。\n"
        f"   - **严禁为了凑满 {low:g}s 或 {high:g}s 从剩余池拉回废话或同义复读**；仅当大幅删改导致全片严重残缺（低于 {min_viable_floor}s）且剩池仍有**尚未讲过的全新维度硬核卖点**时，才按需补入 1–2 段不重复的 3.5–8.5s 完整金句。\n\n"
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
        f"【主商品】{main_product} | 【当前全片时长】{current_total_seconds:.1f}s | 【弹性上限】≤ {high:g}s（建议 {low:g}–{high:g}s，宁缺毋滥、不硬凑下限）\n\n"
        "【硬规则】\n"
        "1. 对每个超长段，在 `replacements` 输出 `clip_index` 和要保留的 `keep_ids`（必须是该段原有子句 ID 的子集，按原先后顺序）：\n"
        "   - 狠刀删掉段内的绕弯铺垫、科普水话、自我复述、喊助理调度或报菜名子句；\n"
        "   - 仅保留最狠的 1–3 句刀锋金句，使该段合并后时长严格控制在 **2.5–8.5 秒（绝对 ≤ 9.5s）** 且语义完整不半截截断！\n"
        "2. **严禁为了凑时长往回灌水**：削瘦后直接保持高密度干净片长即可，`replenish_ids` 默认返回空数组 `[]`；"
        "仅当削瘦后全片严重残缺（低于 35–40s）且下方剩余池存在**与成片已有卖点绝不重复**的 3–8 秒全新维度硬核短金句时，才按需补充 1–2 句。\n"
        "3. 所有 ID 必须严格合规、来自下方原文，不编造、不重复；`reason` ≤ 20 字。\n\n"
        f"【需瘦身的超长段明细】：\n" + "\n\n".join(blocks) + "\n\n"
        f"【可选补时长短金句池（2–8s，不重复且合规）】：\n{rem_text}"
    )
