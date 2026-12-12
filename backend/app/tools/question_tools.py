# 智能组卷工具（LLM 实时出题）。

# generate_questions 的 handler 调 LLM 命制题目并返回结构化 JSON；题目编号、
# 分值分配、知识点 ID 映射等确定性逻辑由 handler 完成，不依赖 LLM
# LLM 只负责内容，确定性任务负责结构。

from typing import Literal

from pydantic import BaseModel, Field

from backend.app.agent.llm_utils import structured_completion
from backend.app.knowledge.loader import load_knowledge_points
from backend.app.retrieval.balance import allocate_scores as _allocate_scores  # S4 上移共用
from backend.app.tools.registry import tool


class GenerateQuestionsParams(BaseModel):
    knowledge_points: list[str] = Field(..., description="要覆盖的知识点名称列表")
    count: int = Field(..., ge=1, le=20, description="生成题目数量")
    difficulty: Literal["简单", "中等", "较难", "混合"] = Field(
        default="混合", description="题目难度"
    )
    question_types: list[Literal["选择题", "填空题", "解答题"]] = Field(
        ..., description="题型列表"
    )
    total_score: int = Field(default=100, ge=1, description="试卷总分")


class RawQuestion(BaseModel):
    """LLM 命制的单道题（未分配 id / 分值 / 知识点 ID）。"""

    type: Literal["选择题", "填空题", "解答题"]
    stem: str = Field(..., min_length=1)
    options: list[str] | None = None
    answer: str = Field(..., min_length=1)
    difficulty: Literal["简单", "中等", "较难"]
    analysis: str = ""


class QuestionSet(BaseModel):
    questions: list[RawQuestion]


@tool(
    name="generate_questions",
    description="根据知识点命制一套题：返回题干、选项、答案、难度与解析。",
    params_model=GenerateQuestionsParams,
)
def generate_questions(params: GenerateQuestionsParams) -> dict:

    # 第一阶段：知识点映射
    kp_data = load_knowledge_points()["knowledge_points"]
    name_to_id = {kp["name"]: kp["kp_id"] for kp in kp_data}
    name_to_desc = {kp["name"]: kp["description"] for kp in kp_data}

    # 起知识点名称来自检索层（DB 82 小学 KP），与种子 KP 体系不同——kp_id 映射
    # 尽力而为：能映射的结构标注，映射不到的如实记录 unmapped，不阻塞出题
    # prompt 以名称+描述为核心输入
    mapped_ids = [name_to_id[n] for n in params.knowledge_points if n in name_to_id]
    unmapped = [n for n in params.knowledge_points if n not in name_to_id]

    kp_lines = "\n".join(
        f"- {n}：{name_to_desc.get(n, '')}" for n in params.knowledge_points
    )
    system = (
        "你是小学数学教师，负责命制规范的随堂测验题。题目必须覆盖给定知识点，"
        "题干清晰、答案正确、解析准确。务必调用 submit_questions 工具，以参数形式提交。"
    )
    user = (
        f"请命制恰好 {params.count} 道题，覆盖以下知识点：\n{kp_lines}\n"
        f"难度：{params.difficulty}；题型：{'、'.join(params.question_types)}；总分 {params.total_score}。\n"
        "要求：选择题 options 为 4 个形如 'A. xxx' 的选项；填空题、解答题 options 为 null。"
    )

    # 第二阶段：调用 LLM 生成题目
    result = structured_completion(system, user, "submit_questions", QuestionSet)
    raw_questions = [q.model_dump() for q in result.questions]

    if len(raw_questions) < params.count:
        return {"error": f"生成的题目数量不足（期望 {params.count}，实际 {len(raw_questions)}）"}
    raw_questions = raw_questions[: params.count]

    # 第三阶段：Python 完成确定性处理
    scores = _allocate_scores(raw_questions, params.total_score)

    questions = []
    for i, q in enumerate(raw_questions):
        questions.append(
            {
                "question_id": f"q{i + 1}",
                "type": q["type"],
                "stem": q["stem"],
                "options": q.get("options"),
                "answer": q["answer"],
                "score": scores[i],
                "difficulty": q["difficulty"],
                # 这里采用的是轮流分配知识点 ID 的方式，而不是根据每道题的实际内容判断知识点。
                # 这是一种确定性分配策略，但不代表每道题一定真正考查对应的知识点。
                # 这个地方可以作为以后优化的方向。
                "knowledge_points": [
                    mapped_ids[i % len(mapped_ids)]
                    ] if mapped_ids else [],
                "analysis": q.get("analysis", ""),
            }
        )

    out = {"questions": questions, "total_score": params.total_score}
    # 如果存在无法映射的知识点，还会额外返回 unmapped_kp_names
    if unmapped:
        out["unmapped_kp_names"] = unmapped  # 如实上报，供调用方/账本核查
    return out

# 装饰器在模块导入、函数定义完成时执行注册。

# 也就是说，当 Python 导入 question_tools.py，执行到这个装饰器时：
# 1. Python 创建 generate_questions 函数对象。
# 2. tool(...) 创建装饰器。
# 3. 装饰器接收到函数对象 fn。
# 4. 装饰器调用 registry.register(...)。
# 5. 注册表保存工具名称、描述、参数 Schema、参数模型和 handler 函数。
# 因此，注册表中保存的并不只是工具名称，还保存了真正负责执行的 Python 函数。

# 这一点很重要：LLM 不会直接执行 Python 函数。LLM 只是根据 Schema 生成工具调用请求，真正调用 handler 的是你自己的程序。
