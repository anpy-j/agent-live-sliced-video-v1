# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）女装垂类 S3 / S4 Schema、Prompt 与判定校验。"""
from __future__ import annotations

import json
import re
from typing import Any

from ..engine.scripts import global_quality
from ..engine.scripts.textnorm import incomplete_ending
from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError

MAX_HOOK_SECONDS = 5.0
HOOK_MIN_SECONDS = 1.5
HOOK_MAX_SECONDS = 4.5

PRO_CUT_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "integer", "minimum": 0},
                    "usable": {"type": "boolean"},
                    "hook_strength": {"type": "integer", "minimum": 0, "maximum": 10},
                    "information_gain": {"type": "integer", "minimum": 0, "maximum": 10},
                    "pain_point": {"type": "string"},
                    "asr_reliable": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": [
                    "id", "usable", "hook_strength", "information_gain",
                    "pain_point", "asr_reliable", "reason",
                ],
            },
        },
    },
    "required": ["decisions"],
}

_EMPTY_PRAISE_RE = re.compile(
    r"^(?:(?:真的|非常|特别|超级|巨|太|好|蛮|挺|很)*(?:好看|漂亮|高级|绝了|喜欢|爱了|温柔|气质|百搭|洋气|精致|舒服|不错|可以|小细节)[啊呀哦吧呢啦了！!。，,\s]*)+$"
)

# 服装/卖点实体词：用于区分“有具体卖点的讲解”与“无实体信息的纯看画面指代句”
_GARMENT_ENTITY_RE = re.compile(
    r"(?:面料|材质|成分|羊绒|羊毛|真丝|桑蚕丝|宋锦|送紧|天丝|纯棉|全棉|亚麻|苎麻|醋酸|香云纱|强捻|强年|针织|牛仔|雪纺|蕾丝|提花|缎面|莫代尔|"
    r"版型|剪裁|裁剪|工艺|走线|褶皱|压褶|双褶|百褶|暗扣|拉链|口袋|内衬|"
    r"显瘦|显高|显白|显腿长|显腿直|遮胯|藏胯|遮肉|遮肚|小肚子|拜拜肉|粗腿|宽肩|溜肩|微胖|梨形|苹果型|小个子|高个子|黄黑皮|冷白皮|"
    r"高腰|中腰|低腰|垂感|垂坠|透气|亲肤|保暖|抗皱|不起球|不掉色|不缩水|不贴腿|不闷汗|不勒|弹力|微弹|立体|收腰|拉长|比例|包容|"
    r"腰头|领口|袖口|下摆|裤腿|裤脚|裙摆|开叉|肩线|腰线|臀围|屯围|胯宽|胸围|"
    r"衬衫|白衬衫|针织衫|打底|卫衣|毛衣|大衣|西装|风衣|外套|开衫|马甲|T恤|半身裙|连衣裙|长裙|短裙|阔腿裤|直筒裤|牛仔裤|西装裤|裙子|裤子|上衣|"
    r"通勤|约会|职场|日常|度假|出游|聚会|上班|逛街|穿搭|搭法|叠穿)"
)

_VISUAL_DEICTIC_RE = re.compile(
    r"^(?:这里|这边|这个位置|这个地方|这一块|这一片|大家看|你看|看这里|看这个|拉近看|近距离看|给你们看|给大家看)|"
    r"(?:整个位置|这个位置|这个地方).{0,6}(?:断开|连着|在这|这样|那样|是空的|做的)"
)

_DANGLING_OBJECTLESS_VERB_RE = re.compile(
    r"^(?:这|这个|这种|这样|那|那个|那种|它|它们)?(?:个|种|样)?(?:都|也|就|还|全)?(?:能|可以|会|能够)?(?:来|去)?(?:搭|配|穿|看|买|入|选|用|做)(?:的|了|着|啊|呀|哦|吧|呢)?$"
)

_PREDICATELESS_MODIFIER_HEAD_RE = re.compile(
    r"^(?:它|它们|这|这个|这种|这款|这条|这件|那|那个).{0,10}(?:做出来的|出来的|做的|上面的|里面的|本身的|自带的|的)[\u4e00-\u9fff]{1,8}$"
)

_PREDICATE_MARKER_RE = re.compile(
    r"(?:是|有|很|非常|特别|超级|太|更|最|不|没|能|会|可以|显|遮|藏|穿|搭|配|带|给|让|把|像|比|越|"
    r"直接|轻松|自然|舒服|舒适|软|硬|滑|亮|挺|垂|轻|厚|薄|宽|紧|高|长|大|小|好|绝|高级|柔和|细腻|立体|流畅|凉爽|透气|保暖|友好|抗皱|亲肤)"
)

_TRAILING_TOPIC_RE = re.compile(r"(?:的话|来说|来讲|方面|上面|里面|这边|这里)$")

PRO_CUT_ISOLATED_MIN_INFO_GAIN = 4


def _strip_punct(text: str) -> str:
    return re.sub(r"[\s。！？!?…，,；;：:、\"'“”‘’（）()]+", "", str(text or "").strip())


def is_empty_praise(text: str) -> bool:
    cleaned = str(text or "").strip()
    if not cleaned:
        return True
    return bool(
        global_quality.EMPTY_PRAISE_OPENING.match(cleaned)
        or _EMPTY_PRAISE_RE.match(cleaned)
    )


def is_visual_deictic_without_entity(text: str) -> bool:
    """识别无实体卖点信息的纯看画面指代句（如「这里整个位置是全部断开的」「你看这个地方」）。"""
    cleaned = _strip_punct(text)
    if not cleaned:
        return False
    if _GARMENT_ENTITY_RE.search(cleaned):
        return False
    return bool(_VISUAL_DEICTIC_RE.search(cleaned))


def is_incomplete_fragment(text: str) -> bool:
    """识别明显无谓语/缺宾语/未说完的孤立残句（如「这种都能来搭」「它做出来的面料光泽」）。"""
    raw = str(text or "").strip()
    cleaned = _strip_punct(raw)
    if len(cleaned) < 4:
        return True
    if incomplete_ending(raw) is not None:
        return True
    if global_quality.CONDITION_START.match(cleaned) and not re.search(r"(?:就|那|会|可以|建议|适合|穿|选|搭)", cleaned):
        return True
    if _DANGLING_OBJECTLESS_VERB_RE.match(cleaned):
        return True
    if _TRAILING_TOPIC_RE.search(cleaned) and len(cleaned) <= 10 and not _PREDICATE_MARKER_RE.search(cleaned):
        return True
    if len(cleaned) <= 16 and _PREDICATELESS_MODIFIER_HEAD_RE.match(cleaned):
        # 去掉「做出来的 / 出来的 / 做的」等定语本身后再判断是否含有谓语
        body_check = re.sub(r"(?:做出来的|出来的|做的|上面的|里面的|本身的|自带的)", "", cleaned)
        if not _PREDICATE_MARKER_RE.search(body_check):
            return True
    return False


def build_pro_cut_judge_prompt(units: list[dict[str, Any]], product_name: str | None = None) -> str:
    payload = [
        {
            "unit": unit["id"],
            "parts": [
                {
                    "id": clause["id"],
                    "text": clause["text"],
                    "seconds": round(float(clause["end"]) - float(clause["start"]), 2),
                }
                for clause in unit["members"]
            ],
        }
        for unit in units
    ]
    if product_name:
        headline = f"你在对一条抖音女装直播口播的候选子句做爆款精剪量化可用性判定，本次主商品是「{product_name}」。\n"
        product_rule = (
            f"主商品判定以「{product_name}」为准：主推其他商品或与「{product_name}」无关的内容判 usable=false；"
            f"把「{product_name}」作为搭配、对比或上身参照来讲时保留。\n"
        )
    else:
        headline = "你在对一条抖音女装直播口播的候选子句做爆款精剪量化可用性判定。\n"
        product_rule = ""
    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        f"{headline}"
        "输入按「句单元」分组，请结合整句语境对每条子句给出量化字段：\n"
        "- id: 子句整数 ID（必须严格覆盖输入中每个 id，不遗漏、不重复）\n"
        "- usable: bool，是否可进入成片\n"
        "- hook_strength: int (0-10)，作为前 3 秒黄金开头的钩子强度：\n"
        "  8-10 分：直接点名身材痛点人群（微胖/梨形/胯宽/小肚子/拜拜肉/小个子/黄黑皮等）、"
        "给出强烈上身显瘦/显高反差结论，或强共鸣穿搭场景；\n"
        "  4-7 分：有具体版型/面料/工艺卖点但开场冲击力一般；\n"
        "  0-3 分：寒暄打招呼、空泛夸赞、过渡废话、依赖上文的残句。\n"
        "- information_gain: int (0-10)，信息密度与实质卖点含量（具体面料成分、剪裁结构、显瘦遮肉部位、搭配方案、场景适配）。\n"
        "- pain_point: string，核心解决的痛点或卖点标签（如「微胖遮胯」「小肚子隐形」「小个子显腿长」「黄黑皮显白」「面料质感」，无则写「无」）。\n"
        "- asr_reliable: bool，转写文本是否清晰可信。\n"
        "- reason: string，简短判定依据。\n\n"
        "严苛红线与准入原则（务必遵守）：\n"
        "1. ASR 可靠性（防误杀同音错字）：Whisper 转写常见同音/近音错字（如「臀围→屯围」「强捻→强年」「宋锦→送紧」「显瘦→现瘦」「垂感→锤感」等）；"
        "只要结合整句语境可清晰理解真实卖点、且口播原意完整通顺，**不得判 asr_reliable=false**，应按真实语义正常评分并保留！"
        "仅当文本确实听不清、完全乱码、语义严重断裂无法还原或明显杂音干扰时，才标 asr_reliable=false 且 usable=false。\n"
        "2. 直播称呼不误杀（区分称呼与水话）：句首或句中带有「姐妹们/宝贝/宝贝们/宝宝/宝宝们/家人们/姑娘们」等普通直播称呼，"
        "**只要紧跟实质版型/面料/显瘦/工艺/穿搭卖点，不得因称呼整句淘汰**（可正常判 usable=true，仅适当压低 hook_strength，避免带寒暄称呼的句子当开头）；"
        "仅淘汰纯场控互动、打招呼、问好、催单、拉停留等无实质卖点的水话（如「姐妹们早上好」「今天给大家看一款」「家人们扣1」）。\n"
        "3. 抖音账号合规红线（douyin-strict）：严禁包含价格、折扣、优惠券、尺码、库存、现货、发货、品牌名、直播催拍/场控互动，命中一律 usable=false。\n"
        "4. 严挡低信息残句、悬空看画面句与空泛夸赞（满足以下任一条判 usable=false，information_gain<=2）：\n"
        "   - 无谓语/缺宾语的孤立残句（如「这种都能来搭」「它做出来的面料光泽」「像这个的话」），除非同句单元内相邻子句紧密连成一个完整主谓卖点；\n"
        "   - 无实体卖点信息的纯看画面指代句（如「这里整个位置是全部断开的」「你看这个地方」「大家看这里」），脱离画面听众完全听不懂具体指什么；\n"
        "   - 空泛夸赞与水词（如「真的很好看」「太绝了」「高级」「小细节」「特别喜欢」且没有具体面料/版型/身材效果支撑）。\n"
        f"{product_rule}"
        "5. 完整卖点不因短被误杀：若在同单元内语义连贯且有实质卖点，可判 usable=true。\n\n"
        f"输入句单元（JSON）：\n{json.dumps(payload, ensure_ascii=False)}"
    )


def validate_pro_cut_decisions(data: dict[str, Any],
                               candidates: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    decisions = data.get("decisions") if isinstance(data, dict) else None
    if not isinstance(decisions, list):
        raise AIReturnError("爆款精剪 S3 返回缺少 decisions 数组")
    by_clause_id = {clause["id"]: clause for clause in candidates}
    expected = set(by_clause_id)
    seen: list[int] = []
    result: dict[int, dict[str, Any]] = {}
    for decision in decisions:
        if not isinstance(decision, dict):
            raise AIReturnError(f"爆款精剪 S3 decision 不是对象：{decision!r}")
        cid = decision.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            raise AIReturnError(f"爆款精剪 S3 decision id 非法：{cid!r}")
        if cid not in expected:
            continue
        usable = decision.get("usable")
        asr_reliable = decision.get("asr_reliable")
        hook_strength = decision.get("hook_strength")
        information_gain = decision.get("information_gain")
        pain_point = decision.get("pain_point")
        reason = decision.get("reason")
        if not isinstance(usable, bool):
            raise AIReturnError(f"爆款精剪 S3 decision {cid} 的 usable 不是布尔值")
        if not isinstance(asr_reliable, bool):
            raise AIReturnError(f"爆款精剪 S3 decision {cid} 的 asr_reliable 不是布尔值")
        if (not isinstance(hook_strength, int) or isinstance(hook_strength, bool)
                or not 0 <= hook_strength <= 10):
            raise AIReturnError(f"爆款精剪 S3 decision {cid} 的 hook_strength 须为 0-10 整数")
        if (not isinstance(information_gain, int) or isinstance(information_gain, bool)
                or not 0 <= information_gain <= 10):
            raise AIReturnError(f"爆款精剪 S3 decision {cid} 的 information_gain 须为 0-10 整数")
        if not isinstance(pain_point, str):
            raise AIReturnError(f"爆款精剪 S3 decision {cid} 的 pain_point 须为字符串")
        if not isinstance(reason, str):
            raise AIReturnError(f"爆款精剪 S3 decision {cid} 的 reason 须为字符串")

        # 强规则兜底：asr_reliable=false、纯空泛夸赞或无实体纯看画面指代句直接判不可用
        normalized_reason = reason.strip()
        text = str(by_clause_id[cid].get("text") or "")
        if not asr_reliable and usable:
            usable = False
            normalized_reason = (normalized_reason + "；ASR不可靠强制剔除").strip("；")
        elif usable and is_empty_praise(text) and information_gain <= 3:
            usable = False
            normalized_reason = (normalized_reason + "；空泛夸赞强制剔除").strip("；")
        elif usable and is_visual_deictic_without_entity(text):
            usable = False
            normalized_reason = (normalized_reason + "；无实体看画面指代句强制剔除").strip("；")

        seen.append(cid)
        result[cid] = {
            "id": cid,
            "usable": usable,
            "hook_strength": hook_strength,
            "information_gain": information_gain,
            "pain_point": pain_point.strip() or "无",
            "asr_reliable": asr_reliable,
            "reason": normalized_reason,
        }
    if len(seen) != len(set(seen)):
        raise AIReturnError("爆款精剪 S3 返回的 id 有重复")
    missing = sorted(expected - set(seen))
    if missing:
        raise AIReturnError(f"爆款精剪 S3 id 覆盖不符：缺少 {missing}")
    return result


def build_pro_cut_order_prompt(hook_candidates: list[dict[str, Any]],
                           body_candidates: list[dict[str, Any]],
                           target: tuple[float, float],
                           *,
                           angle: str,
                           product_name: str | None = None,
                           available: float | None = None,
                           body_usage: dict[int, int] | None = None) -> str:
    low, high = target
    mid = round((low + high) / 2.0, 1)
    roles = "/".join(ORDER_SECTION_ROLES)
    usage = body_usage or {}

    hook_payload = [
        {
            "id": c["id"],
            "text": c["text"],
            "seconds": round(float(c["end"]) - float(c["start"]), 2),
            "hook_strength": c.get("hook_strength", 5),
            "pain_point": c.get("pain_point", "无"),
            "members": c.get("members", [c["id"]]),
        }
        for c in hook_candidates
    ]
    body_payload = [
        {
            "id": c["id"],
            "text": c["text"],
            "seconds": round(float(c["end"]) - float(c["start"]), 2),
            "information_gain": c.get("information_gain", 5),
            "pain_point": c.get("pain_point", "无"),
            "members": c.get("members", [c["id"]]),
            **({"recently_used_count": usage[c["id"]]} if usage.get(c["id"], 0) > 0 else {}),
        }
        for c in body_candidates
    ]
    product_line = (
        f"本片主商品固定为「{product_name}」，main_product 必须原样输出它。\n"
        if product_name else "main_product 给出本片主商品（如「针织开衫」「阔腿裤」）。\n"
    )
    short_note = ""
    if available is not None and available < low:
        short_note = (
            f"注意：可用素材总时长仅 {available:.2f} 秒，低于目标下限 {low:g} 秒；"
            "请精选核心片段确保成片完整流畅，且总时长仍不得超过上限。\n"
        )

    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具。\n"
        "你是抖音女装短视频金牌编导，请基于候选池编排一条高完播、强转化的竖屏口播短视频。\n\n"
        f"【本轮切入角度】{angle}\n"
        "请围绕本轮切入角度挑选开头与核心段落，与其他轮次形成明显差异化。\n\n"
        "【黄金前 3 秒硬规则（最高优先级）】\n"
        f"1. hook 必须是第一个 section，且 hook 所有片段的总时长必须严格 ≤ {MAX_HOOK_SECONDS:g} 秒（理想 2.0–4.0 秒）！严禁超过 5.0 秒的超长开头！\n"
        "2. hook 优先从下方的 hook_candidates（短句/子句级 1.5–4.5s 池）中选取。\n"
        "3. 前 3 秒必须用「身材痛点人群点名（微胖/梨形/胯宽/小肚子/小个子/黄黑皮等）/ 上身显瘦反差结论 / 强共鸣场景痛点」直接开场。\n"
        "4. 严禁以下低质开头：\n"
        "   - 寒暄过渡（姐妹们/宝贝们/家人们/欢迎/今天给大家/接下来给大家/这一款/我们来看一下）\n"
        "   - 空泛夸赞（真的很好看/漂亮/高级/绝了/喜欢）\n"
        "   - 叫卖催单（冲冲冲/上车/拍它/闭眼入/抢起来）\n"
        "   - 悬空指代或因果残句开头（这/这个/它/所以/因此/但是/然后）\n\n"
        "【抖音女装合规红线（douyin-strict）】\n"
        "严禁包含价格、折扣、优惠券、尺码、库存、现货、发货、品牌名相关话术。\n\n"
        "【成片结构、去重控水与时长硬约束】\n"
        f"- section 的 role 只能取 {roles}；hook 必须在首位，cta 若存在必须在末尾。\n"
        "- 建议结构：hook (2-4s) → scene 痛点场景 (0-1段) → selling_point 核心卖点 (覆盖版型/面料/显瘦效果/细节工艺，充分展开且不重复) → proof 信任对比/上身细节 (0-2段) → styling 穿搭场景 (占比严格 ≤ 20%，最多 2-3 段具体场景) → cta (0-1段，无合规号召就省略)。\n"
        "- 严控同卖点重复：同一个核心卖点（如同一面料特性、同一版型/显瘦效果）全片最多选用 1–2 个互补表达，**严禁紧邻车轱辘复读**或换个说法反复车轱辘凑时长。\n"
        "- 严控泛场景注水：styling（穿搭/场景）总时长占比严格控制在 **≤ 20%**（最多 2–3 段具体穿搭或场合片段），绝不堆砌泛泛的“上班约会逛街都能穿”水话凑时长。\n"
        "- 锁定单一主商品、严禁串品：整片严格围绕单一主商品展开（如主商品是半身裙时，绝不可混入主推牛仔裤/连衣裙/上衣等其他单品的片段；仅当其他单品作为本主商品的明确搭配参照时才可保留）。\n"
        "- 优先完整句单元：优先选用语义完整、自洽流畅的完整句单元，尽量减少跨段碎跳、无主语残句和悬空条件句。\n"
        f"- 全片总时长目标为 {low:g}~{high:g} 秒（理想约 {mid:g} 秒），请在保持高信息密度的前提下充分展开核心卖点以命中 {low:g}~{high:g} 秒目标区间，同时**严格不得超过 {high:g} 秒硬上限**；宁可紧凑高密度，绝不注水凑时长。\n"
        f"{short_note}"
        "- 优先选用 body_candidates 中没有标记 recently_used_count 的新鲜片段，尽量降低同素材多剪重合度；只有为了补足叙事完整或时长时才可少量复用。\n"
        "- 注意：若某个 hook 片段的 members 与某个 body 片段的 members 有交集，切勿同时选中它们，避免同一句话在开头和正文重复播放！\n"
        "- ordered_ids 必须等于各 section 的 ids 依次拼接，所有 id 必须来自下方候选池，不重复、不越界。\n\n"
        f"{product_line}"
        f"【Hook 专用短句候选池 hook_candidates（已排除历史用过的开头）】：\n{json.dumps(hook_payload, ensure_ascii=False)}\n\n"
        f"【正文句单元候选池 body_candidates】：\n{json.dumps(body_payload, ensure_ascii=False)}"
    )
