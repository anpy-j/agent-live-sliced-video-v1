# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）三洗漏斗（一洗全文粗捞 / 二洗导演精剪重排 / 三洗观众终审）Schema、文本格式化、分块与 Prompt。"""
from __future__ import annotations

from typing import Any

from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError

# --------------------------------------------------------------------- 常量配置

WASH1_SINGLE_PASS_MAX_CHARS = 28_000
WASH1_CHUNK_MAX_CHARS = 22_000
WASH1_CHUNK_OVERLAP_CLAUSES = 6
PAUSE_BREAK_SECONDS = 3.0

WASH1_POOL_TARGET_SECONDS = (150, 220)
MAX_HOOK_SECONDS = 6.0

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
    "bad_opening",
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

    # 先按自然停顿（> pause_gap）切为连贯段落；单段超 chunk_max_chars 时按子句再切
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

    # 拆开极少数自身超过 chunk_max_chars 的超长无停顿段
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

    # 将段落打包为每块 ≤ chunk_max_chars 的大块，相邻块带少量重叠子句防跨界截断卖点
    chunks: list[list[dict[str, Any]]] = []
    current_chunk: list[dict[str, Any]] = []
    for seg in bounded_segments:
        candidate = current_chunk + seg
        if current_chunk and len(format_clauses_compact(candidate, pause_gap=pause_gap)) > chunk_max_chars:
            chunks.append(current_chunk)
            # 从上一块末尾取少量重叠子句，同时保证加上新 seg 后仍 <= chunk_max_chars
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
            f"【指定主商品】本场主商品已锁定为「{str(product_name).strip()}」，`main_product` 必须围绕它输出，"
            "所有主推其他无关单品的句子一律剔除（仅当其他单品作为本品的内搭或对比参照时少量保留）。\n"
        )
    else:
        product_rule = (
            "【锁定唯一主商品】请通读全文，找出本场讲解最深入、篇幅最重的核心单品作为唯一 `main_product`"
            "（例如「皇室婴驼毛大衣」「羊绒双面尼大衣」「高腰垂感阔腿裤」）；主推其他单品的串品句子一律剔除。\n"
        )

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是顶级抖音女装带货视频剪辑总监，正在执行【一洗 · 全文粗捞】。\n"
        "下方是主播本场直播已过违禁词硬滤后的完整口播全文，每行格式为 `[id|时长s] 文本`，空行代表 >3 秒的自然停顿/换段。\n\n"
        f"{chunk_note}"
        f"{product_rule}\n"
        "【核心识别纪律（极重要，务必逐条遵守）】\n"
        "1. **忽略 Whisper 中文同音/近音错字（观众听的是主播清晰原声，不是文字！）**：\n"
        "   - 语音转写必然把女装高端原料和专业词听错成同音字，例如：\n"
        "     皇室婴驼→黄氏婴驼/黄氏樱驼/黄石婴驼、安第斯→安迪斯、驼绒→妥荣、强捻→强年、宋锦→送紧、\n"
        "     阿尔帕卡/羊驼毛→羊头毛、精纺羊毛→惊访羊毛、羊仔纱→养子纱/羊子沙、臀围→屯围、吊肩→调肩、MaxMara/101801→Maslara。\n"
        "   - 请结合发音与上下文准确还原真实语义，**严禁因错别字漏杀王炸面料、珍稀原料、经典版型或手工工艺卖点**！\n"
        "2. **不因口头禅误杀真卖点**：\n"
        "   - 句子里带「姐妹们/宝贝/宝贝们/宝宝/家人们/看到了吗/真的/其实」等口播口头禅时，只要本句在讲具体面料/版型/工艺/上身效果，**必须保留**！\n"
        "3. **先提炼主商品与 3–5 个核心王炸卖点**：\n"
        "   - `main_product`: 唯一主商品名称；\n"
        "   - `core_selling_points`: 3–5 条本品最具杀伤力的硬核王炸卖点（如珍稀原料/产地/克重、顶奢经典版型/廓形显瘦、核心工艺/质感实测、穿着体感与耐穿价值）。\n"
        "4. **成串保留连贯讲货段，捞足 ~150–220 秒高价值干货池**：\n"
        "   - 主播连续几句把同一个面料、版型、工艺或对比讲透时，**尽量整串连贯保留**，不要只抠孤零零的一句导致语义断裂。\n"
        "   - 重点捞取：原料成分/产地/克重/稀有度/手感光泽/保暖轻盈、经典版型/肩线/领型/腰身比例/显瘦显气场、工艺细节/双面呢/水波纹/不易起球/耐穿年限、有冲击力的开场金句或认知反差。\n"
        "5. **以下 6 类低价值垃圾直接剔除，绝不放入干货池**：\n"
        "   - ❌ 挑色答疑/颜色对比（如“年纪小买灰的想显瘦买黑的”“黑色百搭不挑人”“黑灰穿的年头更长”“纠结驼色还是灰色”）；\n"
        "   - ❌ 尺码/身高/体重/长短答疑（如“1米6以上穿长的159以下穿短的”“120斤穿什么码”“长款还是短款怎么选”）；\n"
        "   - ❌ 场控闲聊/问等不等/改链接/吊牌误写解释/催单/纯看画面废话（如“有没有人在等”“先上毛衣套装”“写错吊牌你不用担心”“大家看这里”“拉近看一下”“我穿一下别的颜色”）；\n"
        "   - ❌ 空泛夸赞水话（如“真的很好看”“太高级了”“绝了”“特别有气质”且无具体面料/版型支撑）；\n"
        "   - ❌ 万能穿搭报菜名（如“上班约会逛街旅游都能穿”“配牛仔裤裙子都行”）；\n"
        "   - ❌ 串品句子（主推本场其他衣服/毛衣/裙子/另一款大衣的句子）。\n\n"
        "【输出格式要求】\n"
        "- `selected_ids` 必须按原文时间顺序排列，每个整数 ID 必须 100% 原样取自下方 `[id|...]`，不重复、不编造。\n"
        "- `summary` 用 1–2 句话简述捞出的干货池亮点与剔除的主要杂音。\n\n"
        f"【S2 全文口播稿】：\n{compact_text}"
    )


def validate_wash1_response(data: dict[str, Any],
                            valid_clauses: list[dict[str, Any]],
                            *,
                            product_name: str | None = None) -> dict[str, Any]:
    """严格校验一洗返回：过滤所有非法 ID、去重保序，确保 100% 来自 S2 合法池。"""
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
    for item in raw_ids:
        if not isinstance(item, int) or isinstance(item, bool) or item not in valid_by_id:
            dropped_invalid.append(item)
            continue
        if item in seen:
            continue
        seen.add(item)
        selected_ids.append(item)

    if not selected_ids:
        raise AIReturnError("一洗未返回任何合法的 S2 子句 ID")

    # 按原文时间顺序保序（一洗产出的是原文时间序干货池）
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
        if points else "  （请从下方干货池提炼本品 3–4 个最强硬核卖点）"
    )
    product_line = (
        f"【唯一主商品】{main_product}（`main_product` 请围绕本商品命名，严禁串品）\n"
        if main_product else "【唯一主商品】请根据干货池明确输出本品名称 `main_product`，严禁串品。\n"
    )

    anti_collision_block = ""
    if used_hook_ids:
        id_list = ", ".join(str(x) for x in used_hook_ids)
        anti_collision_block = (
            "\n【多剪防撞车硬要求】\n"
            f"- 以下子句 ID 已在同素材历史成片开头使用过：[{id_list}]。\n"
            "- 本轮 `hook` 开头**严禁复用上述 ID**，必须另选一组全新的王炸开头，并在正文卖点侧重与结构上做出明显差异化！\n"
        )

    angle_block = ""
    if angle and str(angle).strip():
        angle_block = f"\n【本轮指定切入方向】{str(angle).strip()}（请优先围绕该方向挑选王炸开头与卖点主线）\n"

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
        "下方是一洗捞出的高价值干货池（按原文时间顺序排列，`[id|时长s] 文本`，空行表示自然停顿换段）。\n"
        "同样请忽略 Whisper 中文同音错字（如皇室婴驼→黄氏婴驼、安第斯→安迪斯、驼绒→妥荣、强捻→强年、宋锦→送紧），按主播清晰原声语义编排！\n\n"
        f"{product_line}"
        f"【核心王炸卖点】\n{points_block}\n"
        f"【当前干货池体量】{len(pool_clauses)} 句 / 共 {pool_dur:.1f} 秒\n"
        f"{anti_collision_block}"
        f"{angle_block}\n"
        "【硬标准 1：黄金前 3–5 秒王炸开头（最高优先级）】\n"
        "1. 第一个 section 必须是 `hook`（1–2 句，总时长控制在 3–5 秒，上限不超过 6 秒）。\n"
        "2. 前 1–2 句必须让观众瞬间听懂：**① 你在卖什么品（亮品）+ ② 本场最强王炸/珍稀原料/视觉反差/硬数据/顶奢同源版型/强痛点**！\n"
        "3. **按品类自动选最炸钩子**（不硬锁“身材痛点”）：高定大衣/婴驼毛/羊绒优先打顶奢原料、经典版型或震撼质感反差；裤装/裙装可打显瘦遮胯痛点或视觉反差，以本品最强杀伤力为准。\n"
        "4. **绝对禁止的烂开头**：\n"
        "   - ❌ 尺码/身高答疑（如“1米6穿长的159穿短的”）；\n"
        "   - ❌ 挑色答疑/颜色对比（如“买灰还是买黑”“黑色百搭”）；\n"
        "   - ❌ 局部细节答疑、场控寒暄（姐妹们今天看这款/有没有人等）；\n"
        "   - ❌ 无主语残句或悬空指代开头（这/这个/它/所以/而且/这一件）。\n\n"
        "【硬标准 2：方案 B 带货主线重排（成串讲透，严禁碎片乱跳）】\n"
        "1. 按高转化带货主线排布：**亮品王炸开头 (`hook`) → 核心卖点 1（讲透）→ 核心卖点 2（讲透）→ 核心卖点 3 / 工艺实测 (`proof`) / 高质感场景收口 (`styling` 或自然收尾)**。\n"
        "2. **同一卖点的连续原句必须保持原时间顺序整串保留**！例如原文连续的 `[45][46][47]` 在讲同一面料或版型，必须按 `[45, 46, 47]` 紧挨着整串排入，**严禁拆成 2 秒碎片东拼西凑乱跳**！\n"
        "3. **废除死板五段模板**：没有高质量的 `scene` / `styling` / `cta` 就直接省略，绝不为了凑模块强塞泛泛的穿搭报菜名或空洞结尾！\n"
        "4. 同一卖点讲透即可，绝不车轱辘来回复读。\n\n"
        "【硬标准 3：80–100s 高密度容错体量】\n"
        f"- 成片目标总时长：**{low:g}–{high:g} 秒**（理想约 {mid:g} 秒），留足后期手工微调与气口快剪的容错空间。\n"
        "- 请用真正高价值的次级卖点、工艺细节、质感实测与穿着体感把内容做厚做透，**严禁塞入挑色/尺码答疑、空泛夸赞或车轱辘重复凑时长**。\n"
        f"{short_pool_note}"
        "\n【输出格式要求】\n"
        "- 每个 section 填 `role`（hook 必须在首位，cta 若存在必须在末尾）、`topic`（简短卖点主题，如「亮品王炸开头」「珍稀皇室婴驼毛原料」「经典101801廓形版型」）、`ids`（子句 ID 列表）。\n"
        "- `ordered_ids` 必须严格等于各 section 的 `ids` 依次拼接，所有 ID 必须 100% 来自下方干货池，不重复、不编造。\n"
        "- `hook_reason` 用一句话说明为什么选这个开头。\n\n"
        f"【一洗高价值干货池】：\n{pool_text}"
    )


# ------------------------------------------------------------------ 三洗 Prompt


def build_wash3_prompt(wash2_result: dict[str, Any],
                       pool_by_id: dict[int, dict[str, Any]],
                       remaining_pool: list[dict[str, Any]],
                       target_seconds: tuple[float, float],
                       *,
                       core_selling_points: list[str] | None = None,
                       used_hook_ids: list[int] | None = None) -> str:
    low, high = target_seconds
    main_product = wash2_result["main_product"]
    total_sec = float(wash2_result["total_seconds"])
    hook_sec = float(wash2_result["hook_seconds"])

    script_lines: list[str] = []
    seq = 1
    for sec in wash2_result["sections"]:
        role = sec["role"]
        topic = sec.get("topic") or role
        sec_dur = sum(_clause_duration(pool_by_id[cid]) for cid in sec["ids"] if cid in pool_by_id)
        script_lines.append(f"--- [{role}] {topic}（{sec_dur:.1f}s） ---")
        for cid in sec["ids"]:
            clause = pool_by_id[cid]
            script_lines.append(f"{seq:02d}. {format_clause_line(clause)}")
            seq += 1
    script_text = "\n".join(script_lines)

    remaining_text = format_clauses_compact(remaining_pool) if remaining_pool else "（无剩余候选句）"
    remaining_dur = round(sum(_clause_duration(c) for c in remaining_pool), 1)

    anti_collision_line = ""
    if used_hook_ids:
        anti_collision_line = f"- 若需替换开头，严禁使用同素材历史已用开头 ID：{used_hook_ids}。\n"

    points_line = "、".join(core_selling_points or []) or "（见成片上下文）"

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是一位极其挑剔的抖音女装真实买家兼终审监制，正在执行【三洗 · 观众终审把关】。\n"
        "请从头到尾像刷抖音一样连读下方二洗排好的成片台词（同样忽略 Whisper 同音错字，按主播清晰原声理解）。\n\n"
        f"【主商品】{main_product}\n"
        f"【核心卖点参考】{points_line}\n"
        f"【二洗成片概况】共 {len(wash2_result['ordered_ids'])} 句 / 总时长 {total_sec:.1f}s（开头 hook {hook_sec:.1f}s），"
        f"目标容错区间 {low:g}–{high:g}s。\n\n"
        "【只查 4 个硬伤（其余细微瑕疵一律放行）】\n"
        "1. `bad_opening`（前 3–5 秒开头硬伤）：前 1–2 句有没有瞬间让人听懂卖什么品 + 够不够抓人？"
        "如果是尺码答疑、挑色对比、寒暄废话、无主语残句或平淡流水账，必须替换为王炸开头！\n"
        "2. `fluff_or_qa`（漏网垃圾/残句）：有没有混入挑色答疑、尺码/身高答疑、场控催单、无主语残句/悬空指代（脱离画面听不懂）、纯空泛夸赞水话？\n"
        "3. `repetition`（车轱辘复读）：有没有同一个卖点翻来覆去车轱辘重复讲？\n"
        "4. `off_product_or_break`（串品或逻辑断层）：有没有突然跳到别的单品，或相邻句子明显语义断裂接不上？\n\n"
        "【核心纪律（务必遵守）】\n"
        "- **没硬伤直接原样放行！** 若上述 4 点均无明确硬伤，直接返回 `approved: true`，`issues: []`，"
        "`revised_sections: []`，`revised_ordered_ids: []`。**绝不为了改而改，绝不把好片剪碎！**\n"
        "- **有硬伤才精准动刀，且保住体量不缩水！** 若发现明确硬伤，设 `approved: false`，在 `issues` 逐条写明原因，"
        "并在 `revised_sections` / `revised_ordered_ids` 给出精修后的完整成片序列：\n"
        f"  - 只精准删除/替换硬伤句子；若删除后总时长低于 {low:g}s，请从下方「剩余高价值干货池」中补入不重复的高价值卖点（尽量整串连贯补入），"
        f"保住 {low:g}–{high:g}s 的容错体量（不要用垃圾凑）。\n"
        f"{anti_collision_line}"
        "- `revised_ordered_ids` 必须等于 `revised_sections` 各段 `ids` 依次拼接，所有 ID 必须 100% 来自「二洗成片」或「剩余干货池」，严禁编造或重复。\n\n"
        f"【二洗排好的整段连读成片】：\n{script_text}\n\n"
        f"【一洗剩余高价值干货池（共 {len(remaining_pool)} 句 / {remaining_dur:.1f}s，仅替换/补时长时取用）】：\n{remaining_text}"
    )
