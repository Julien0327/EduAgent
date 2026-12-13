"""执行器（Executor）

封装工具调用与结果校验
固定工作流中，Executor 以"单工具调用"模式运行，由工作流显式指定要调用的工具
而非让 LLM 自主决定调用序列（避免自由 ReAct 的跑飞 / 死循环风险）
LLM 工具内部的传输重试与结构化校验重试已由 llm_utils.structured_completion 承担。
"""
import time

from backend.app.tools.registry import registry


class ToolError(Exception):
    """工具调用返回 error 时的可预期错误（消息对用户友好）。"""
    pass


def run_tool(name: str, params: dict) -> dict:
    """调用注册表工具并校验结果；结果含 error 时抛 ToolError。

    向 tracing.collector 记录工具名与耗时（kind='tool'），采集失败不阻断调用。
    """
    from backend.app.tracing import collector as tracing

    t0 = time.perf_counter()
    error = None
    try:
        # 调用 registry.execute()，让注册表找到工具并执行
        result = registry.execute(name, params)
        if isinstance(result, dict) and "error" in result:
            error = result["error"]
            # 失败返回 ToolError
            raise ToolError(result["error"])
        # 成功返回 result
        return result
    except ToolError:
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    # 无论成功还是失败，都尝试记录工具名称、耗时和错误信息
    finally:
        try:
            tracing.record_tool_call(
                name, int((time.perf_counter() - t0) * 1000), error=error)
        except Exception:
            pass








# Qsc handwritten notes(手写小笔记)：

# workflow 负责决定业务步骤和执行顺序；
# run_node() 负责执行一个工作流节点；
# executor 负责执行节点函数内部需要调用的工具；


# a few questions left:

# - 为什么工具参数用 Pydantic 模型定义？

# - 为什么 registry.execute() 不抛异常，而是返回 {"error": ...} ？(为什么设计成字典，而不是直接 raise？)
# 因为 Registry 希望把不同类型的工具错误统一成一种结果格式：
# {"error": "具体错误信息"}
# 这样调用它的上层就不需要分别处理 ValidationError、KeyError、工具内部异常等各种异常类型。
# 它只需要检查结果中有没有 "error"。
# 这里有个背景：工具调用协议通常需要把工具执行结果反馈给大模型。
# 如果结果是结构化的错误信息，上层就可以把错误信息交给模型，让模型尝试修正参数或调整后续处理。
# 不过要注意：返回 {"error": ...} 本身不等于已经实现了自动重试或自动纠错。 
# 目前这份 executor.py 并没有展示一个自动把错误回喂大模型的循环。它只是把错误转换成异常并向外传播。
# 是否进一步回喂，要看调用它的代码有没有专门实现。

# - 为什么 run_tool() 又把 error 转成 ToolError ？
# 因为错误字典适合表达工具执行结果，而异常适合让程序的正常执行流程中断。
# 这里实际上是一个错误处理边界：
# - Registry：把内部错误整理成统一的结构化结果。
# - Executor：把错误结果转换成程序能够处理的异常。
# - Workflow：决定任务失败后如何处理。

# - 为什么 Word/Excel/PDF 生成服务**不注册成工具**？
# - 工具调用失败时，Trace 里记录了什么？
# - 同一个 Pydantic 模型在工具层被用了几次？分别在哪？
# - 如果工具参数校验失败，错误会在哪一层被拦下？
# - Trace 里的 `kind='tool'` 记录是在哪里写的？失败时记什么？
