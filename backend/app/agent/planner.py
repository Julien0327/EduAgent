"""任务规划器（Planner）。

用 1 次 LLM 调用把自然语言任务解析为结构化计划（工作流 + 参数），对应技术方案 §4。
LLM 解析失败或章节缺失时，回退到基于关键词的确定性解析，保证现场演示稳定。
"""
import re
from typing import Literal
from backend.logging_config import get_logger

from pydantic import BaseModel, Field

from backend.app.agent.llm_utils import structured_completion


# 定义任务需要哪些参数
class PlanParams(BaseModel):
    subject: str = Field(default="数学", description="学科")
    chapter: str = Field(default="", description="章节，如：分数与百分数")
    # 默认题量10道
    count: int = Field(default=10, ge=1, le=20, description="题量")
    difficulty: Literal["简单", "中等", "较难", "混合"] = Field(default="混合", description="难度")
    # 没有题型限制时，默认题型为选择题、填空题、解答题
    question_types: list[Literal["选择题", "填空题", "解答题"]] = Field(
        default_factory=lambda: ["选择题", "填空题", "解答题"], description="题型"
    )
    total_score: int = Field(default=100, ge=1, description="总分")
    topic: str = Field(default="", description="教案主题")


# 定义最终的任务计划结构
class TaskPlan(BaseModel):
    workflow: Literal["exam_loop", "question_gen", "lesson_plan"]
    params: PlanParams
    # 提供信息不足时，提出追问问题，最多追问 2 轮（由 API 层限制）。
    # 信息足够时为 None，不触发追问。
    need_clarification: str | None = None


# 用《》判断章节内容，若没有则返回空字符串
def _extract_chapter(prompt: str) -> str:
    m = re.search(r"《(.+?)》", prompt)
    if m:
        return m.group(1)
    return ""


DEFAULT_PRIMARY_CHAPTER = "分数、百分数与几何"


def _default_primary_chapter() -> str:
    """默认章节从种子数据读取；读取失败时退回常量。"""
    try:
        from backend.app.knowledge import loader
        chapter = loader.load_knowledge_points().get("chapter", "")
        return chapter or DEFAULT_PRIMARY_CHAPTER
    except Exception:
        return DEFAULT_PRIMARY_CHAPTER


# 兜底方案：LLM 解析失败，或解析成功但章节仍缺失时，按关键词判断工作流。
def fallback_plan(prompt: str) -> TaskPlan:
    """确定性兜底：按关键词判断工作流，并抽取《》中的章节（默认种子章节）。"""
    # 用关键词判断选择工作流
    default_chapter = _default_primary_chapter()
    explicit_chapter = _extract_chapter(prompt)
    chapter = explicit_chapter or default_chapter
    if "教案" in prompt or "教学设计" in prompt:
        workflow = "lesson_plan"
        topic = explicit_chapter or default_chapter
    elif ("分析" in prompt) or ("报告" in prompt) or ("学情" in prompt):
        workflow = "exam_loop"
        topic = ""
    else:
        workflow = "question_gen"
        topic = ""
    clarification = None
    if not explicit_chapter:
        clarification = "请告诉我具体章节或主题，例如《分数与百分数》"
    return TaskPlan(
        workflow=workflow,
        params=PlanParams(chapter=chapter, topic=topic),
        need_clarification=clarification,
    )

logger = get_logger("app.agent.planner")

def plan(prompt: str, history: list[dict] | None = None) -> TaskPlan:

    # history：多轮上下文（最近 6 轮、已截断）
    # planner结合会话历史消解指代（如"再出一份"→沿用上轮章节）
    system = (
        "你是教学任务规划器，负责把老师的自然语言需求解析为结构化计划。"
        "从需求中抽取学科、章节、题量、难度、题型，并判断要执行的工作流：\n"
        "- exam_loop:章节小测一条龙（出卷 + 成绩分析 + 学情报告）\n"
        "- question_gen:只智能组卷（出试卷 + 答题卡）\n"
        "- lesson_plan:生成教案\n"
        "信息严重不足（如完全看不出章节与任务类型）时，在 need_clarification "
        "字段给出一个简短的追问问题；信息足够则 need_clarification 留空。\n"
        "务必调用 submit_plan 工具提交结果。"
    )
    # 1 次 LLM 调用解析自然语言任务为结构化计划
    try:
        result = structured_completion(
            system,
            prompt,
            "submit_plan",
            TaskPlan,
            history=history
        )
    # LLM 解析失败时回退到确定性解析
    except Exception:
        logger.exception("LLM 解析失败，回退到确定性解析")
        return fallback_plan(prompt)
    
    # 章节来源：优先用 LLM 结果；为空则用《》抽取；仍为空则整体走 fallback_plan()
    result.params.chapter = result.params.chapter or _extract_chapter(prompt)
    if not result.params.chapter:
        return fallback_plan(prompt)
    return result


# 章节从哪里来？按优先级：
# 1. LLM 解析结果
# 2. prompt 中《》里的章节
# 3. 种子数据的默认章节（fallback_plan）