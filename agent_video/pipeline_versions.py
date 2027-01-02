"""Job-local routing. Never change the V1 stage sequence or its defaults."""
from __future__ import annotations

V2_STAGES = [
    ("asr", "语音转写与切分", 20),
    ("filter", "规则粗筛", 40),
    ("judge", "V2 完整表达整理", 60),
    ("order", "V2 成片编排", 75),
    ("review", "V2 成片验收", 90),
    ("render", "渲染成片", 100),
]


CLEAN_CUT_STAGES = [
    ("asr", "语音转写与切分", 30),
    ("filter", "规则粗筛", 65),
    ("render", "合片渲染与字幕", 100),
]

PRO_CUT_STAGE_NAMES = {
    "asr": "语音转写与切分",
    "filter": "规则粗筛",
    "judge": "爆款精剪 一洗全文粗捞",
    "order": "爆款精剪 二洗重排与三洗终审",
    "render": "爆款精剪 渲染与后处理",
}

PRO_CUT_DEFAULT_TARGET = (55.0, 120.0)
PRO_CUT_DEFAULT_TARGET_STR = "55-120"

DIRECT_PUBLISH_DEFAULT_TARGET = (95.0, 130.0)
DIRECT_PUBLISH_DEFAULT_TARGET_STR = "95-130"

DRAFT_CLEAN_STAGES = [
    ("asr", "音频缓存转写", 1),
    ("clean", "AI 语义去杂", 2),
    ("draft", "直写剪映草稿", 3),
]

DIRECT_PUBLISH_STAGES = [
    ("asr", "音频缓存转写", 1),
    ("story", "AI 文案与字幕校对", 2),
    ("vision", "视觉巡检与静音垫镜", 3),
    ("gate", "发布质检门", 4),
    ("deliver", "草稿与直发交付", 5),
]

LITE_VERSIONS = frozenset({"draft_clean", "direct_publish"})


def normalize_version(value: object = None) -> str:
    version = "v1" if value is None else str(value).strip().lower()
    if version == "pro-cut":
        version = "pro_cut"
    elif version == "draft-clean":
        version = "draft_clean"
    elif version == "direct-publish":
        version = "direct_publish"
    if version not in {"v1", "pro_cut", "v2", "v3", "clean_cut", "draft_clean", "direct_publish"}:
        raise ValueError(
            "剪辑版本必须是 AI 直发成片(direct_publish)、AI 去杂底稿(draft_clean)、"
            "V1、爆款精剪(pro_cut)、V2、V3 或 纯净粗剪(clean_cut)"
        )
    return version


def stages_for(version: object, legacy: list) -> list:
    version = normalize_version(version)
    if version == "draft_clean":
        return DRAFT_CLEAN_STAGES
    if version == "direct_publish":
        return DIRECT_PUBLISH_STAGES
    if version == "pro_cut":
        return [(sid, PRO_CUT_STAGE_NAMES.get(sid, name), pos) for sid, name, pos in legacy]
    if version == "v2":
        return V2_STAGES
    if version == "clean_cut":
        return CLEAN_CUT_STAGES
    if version == "v3":
        return [(sid, "V3 AI 精选编排" if sid == "order" else name, pos) for sid, name, pos in legacy]
    return legacy
