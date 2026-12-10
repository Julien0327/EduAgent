# 执行器（Executor）

# 封装工具调用与结果校验
# 固定工作流中，Executor 以"单工具调用"模式运行，由工作流显式指定要调用的工具
# 而非让 LLM 自主决定调用序列（避免自由 ReAct 的跑飞 / 死循环风险）
# LLM 工具内部的传输重试与结构化校验重试已由 llm_utils.structured_completion 承担。

import time

from backend.app.tools.registry import registry


class ToolError(Exception):
    # 工具调用返回 error 时的可预期错误（消息对用户友好）
    pass


def run_tool(name: str, params: dict) -> dict:
    # 调用注册表工具并校验结果；结果含 error 时抛 ToolError

    # 向 tracing.collector 记录工具名与耗时（kind='tool'）
    # 采集失败不阻断调用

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
# - 为什么 `registry.execute()` 不抛异常，而是返回 `{"error": ...}`？
# - 为什么 `run_tool()` 又把 error 转成 `ToolError`？
# - 为什么 Word/Excel/PDF 生成服务**不注册成工具**？
# - 工具调用失败时，Trace 里记录了什么？
# - 同一个 Pydantic 模型在工具层被用了几次？分别在哪？
# - 如果工具参数校验失败，错误会在哪一层被拦下？
# - 为什么 `create_exam_docx` 等文档操作不放进工具注册表？
# - Trace 里的 `kind='tool'` 记录是在哪里写的？失败时记什么？
