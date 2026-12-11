# Tool 注册表

# 统一管理 Agent 可用的工具：
# 提供 OpenAI Function Calling 所需的 schema，以及带校验的执行入口

# 工具分为两类：

    # 1、LLM 工具（
            # search_knowledge_points;
            # generate_questions;
            # generate_diagnosis;
        # ）
    # 注册进注册表，可被 Executor 的工具循环调用；

    # 2、确定性文档服务（
            # exam_docx;
            # answer_sheet;
            # report_pdf;
            # lesson_plan
        # ）
    # 不进注册表，由 Workflow 确定性调用，LLM 拿不到它们的 schema。

# 这是该项目刻意做出的设计：
# 让大模型能使用检索、生成、诊断等能力，
# 但不把 Word、PDF 等文档生成服务的调用权交给大模型自由决定。

# 参数校验用 Pydantic 模型作为单一来源：
# 既通过 model_json_schema() 生成给LLM 的 tools 参数，
# 又在执行前用 model_validate() 做严格校验，不新增 jsonschema 依赖。

from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel, ValidationError


# 工具的数据结构
@dataclass
class Tool:
    name: str
    description: str
    parameters: dict              # JSON Schema（发给 LLM）
    params_model: type[BaseModel]
    handler: Callable             # 接收 params_model 实例，返回 dict


# 工具注册表类
class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    # 注册工具
    def register(
        self, name: str, description: str, params_model: type[BaseModel], handler: Callable
    ) -> None:
        self._tools[name] = Tool(
            name=name,
            description=description,
            parameters=params_model.model_json_schema(),
            params_model=params_model,
            handler=handler,
        )

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    # 详细说明见底部备注
    def get_schemas(self) -> list[dict]:
        # 返回全部工具的 OpenAI tools 格式 schema 列表
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in self._tools.values()
        ]

    # 这里是真正执行的函数
    def execute(self, name: str, params: dict) -> dict:
        # 校验入参并执行工具；任何失败都返回 {"error": ...}，不向外抛异常。
        tool = self._tools.get(name)
        # 找到工具
        if tool is None:
            return {"error": f"未知工具：{name}"}
        # 参数校验
        try:
            validated = tool.params_model.model_validate(params)
        except ValidationError as exc:
            return {"error": f"参数校验失败：{exc.errors()}"}
        # 执行函数
        try:
            return tool.handler(validated)
        except Exception as exc:  # 工具异常统一转结构化错误，回喂 LLM 自纠
            return {"error": f"工具执行失败：{exc}"}


registry = ToolRegistry()


def tool(name: str, description: str, params_model: type[BaseModel]):
    # 装饰器：把函数注册为工具（入参经 params_model 校验后传给函数）。
    def decorator(fn: Callable):
        registry.register(name, description, params_model, fn)
        return fn
    return decorator








# Qsc handwritten notes(手写小笔记)：

# Tool 就是 Agent 可以调用的一项具体能力，通常由一个 Python 函数实现

# 比如， Agent 要生成一份数学试卷，可能需要先检索知识点，再生成题目。

# 这些能力都可以封装成 Python 函数，作为 Tool 供系统调用。

# 所以，可以这样理解：

# - Tool：一项可以被调用的能力。
# - Handler：真正实现这项能力的 Python 函数。
# - Executor：负责发起工具调用、检查结果和记录耗时。
# - Registry：负责管理有哪些工具，以及每个工具对应哪个函数。

# 备注，Registry 还有一个很重要的作用：向大模型提供工具说明

# 你可能注意到 registry.py 里还有：

#       def get_schemas(self) -> list[dict]:

# 它会把注册的工具整理成 OpenAI Function Calling 要求的格式。

# 为什么要这么做？

# 因为大模型本身并不能直接执行你 Python 项目里的函数。

# 你需要先把工具的名称、用途、参数格式告诉大模型。大模型才能知道：
# - 有哪些工具可以用？
# - 每个工具有什么作用？
# - 调用时应该传什么参数？

# 这份工具说明就是 Schema。

# 所以，Registry 不只是一个保存函数的字典，它还承担着工具管理和工具 Schema 提供的职责。
