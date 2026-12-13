"""工作流编排（Workflow）。

预定义工作流 + 节点内单工具调用。
三个工作流：
- exam_loop：种子题库出卷 + 成绩分析 + 学情报告
- question_gen：智能组卷，LLM 实时出题
- lesson_plan：AI 教案生成

工作流由 Python 函数按固定顺序组成；任一节点失败即中止（fail-fast），
配合全局超时上限，杜绝无限循环
出卷与成绩分析两者都用种子题库，保证试卷 / 答题卡 / 报告数据一致
"""
import json
import time

from pydantic import BaseModel, Field

from backend.app.agent.context import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STEP_DONE,
    STEP_FAILED,
    STEP_RUNNING,
    TaskContext,
    task_store,
)
from backend.app.agent.executor import run_tool
from backend.app.agent.llm_utils import structured_completion
from backend.app.agent.planner import plan
from backend.app.knowledge import loader
from backend.app.services import answer_sheet, exam_docx, lesson_plan, report_pdf, score_analysis
from backend.app.storage import db, file_store
from backend.logging_config import task_logger
from backend.interop.orchestrator import orchestrate_sync
from backend.interop.config import AcpSettings

WORKFLOW_TIMEOUT = 180  # 180 秒，全局任务上限

# 产物文件名
EXAM_FILE = "01_试卷.docx"
ANSWER_SHEET_FILE = "02_答题卡.xlsx"
REPORT_FILE = "03_学情报告.pdf"
LESSON_PLAN_FILE = "01_教案.docx"
DIAGNOSIS_FILE = "04_诊断结果.json"
DIAGNOSIS_PDF_FILE = "05_学情诊断报告.pdf"
CRITIQUE_FILE = "03_质检报告.json"  # question_gen 质检回流产物


#定义数据结构
class ProcessStep(BaseModel):
    """教案里的一个教学环节：step 是环节名，detail 是具体内容。"""

    step: str
    detail: str


class LessonPlanContent(BaseModel):
    """教案正文内容结构，匹配 structured_completion 的 submit_lesson_plan 工具 schema，
    也匹配 lesson_plan.create_lesson_plan_docx 的 content。
    """

    objectives: list[str]
    key_points: str
    difficult_points: str
    process: list[ProcessStep]
    homework: str


# ---------- 节点 ----------

# 理解任务意图，调用 Planner 
def _understand_task(ctx: TaskContext) -> str:
    # 返回一个结构化对象p，包含 workflow + params
    p = plan(ctx.prompt)
    # 确定执行的工作流类型（exam_loop / question_gen / lesson_plan）
    ctx.workflow = p.workflow
    # 将解析出的参数存入 ctx.params，进行数据交接，供后续节点使用
    ctx.params = p.params.model_dump()
    return f"识别为 {p.workflow}，章节「{p.params.chapter}」"


# 检索知识点
def _fetch_knowledge(ctx: TaskContext) -> str:
    params = ctx.params
    r = run_tool("search_knowledge_points", {
        # 如果 params 中存在 subject，就使用它；如果不存在，就使用默认值 "数学"
        "subject": params.get("subject", "数学"),
        # 如果没有 chapter，先返回空字符串。如果最终结果为空，再使用 "综合"
        "query": params.get("chapter", "") or "综合",
        "stage": params.get("stage"),
    })
    # Python 小语法：列表推导式（List Comprehension）
    kps = r["knowledge_points"]
    ctx.params["knowledge_points"] = [kp["name"] for kp in kps]
    # 引用追踪，图谱检索到的知识点在 ctx.citations 中登记，供后续产物装配使用
    # used_in 由产物装配节点补齐
    # 将来生成的试卷、教案等产物，就可以追溯它们使用了哪些知识库内容
    for kp in kps:
        ctx.citations.record("kp", kp["ref"])
    return f"检索到 {len(kps)} 个知识点"


# 加载种子题库
def _generate_exam_seed(ctx: TaskContext) -> str:
    """exam_loop 专用：加载种子题库，保证出卷和成绩分析使用同一套题。"""
    bank = loader.load_question_bank()
    ctx.params["title"] = bank["title"]
    ctx.params["questions"] = bank["questions"]
    ctx.params["question_bank"] = bank
    # 题库取数登记题目引用（ref=seed:<id>，loader 注入）
    for q in bank["questions"]:
        ctx.citations.record("question", q["ref"])
    return f"加载题库 {len(bank['questions'])} 道题（总分 {bank['total_score']}）"


# 调用大模型实时生成试题
def _generate_questions_llm(ctx: TaskContext) -> str:
    """智能组卷（question_gen）出题。"""
    params = ctx.params
    # 把前面检索到的知识点、题目数量、难度、题型和总分参数传递给 generate_questions 工具。
    r = run_tool("generate_questions", {
        "knowledge_points": params.get("knowledge_points", []),
        "count": params.get("count", 10),
        "difficulty": params.get("difficulty", "混合"),
        "question_types": params.get("question_types", ["选择题", "填空题", "解答题"]),
        "total_score": params.get("total_score", 100),
    })
    # 如果工具返回了错误，就抛出异常
    if "error" in r:
        raise ValueError(f"出题失败：{r['error']}")
    # 然后进行了第二层检查：即使工具没有返回 error，也要检查有没有真正生成题目。
    # 如果没有题目，就不能继续生成试卷，并提示异常
    questions = r.get("questions") or []
    if not questions:
        raise ValueError("出题失败：未生成任何题目")
    # 如果一切顺利，就把生成的题目存入 ctx.params 中，提供上下文，给后续节点用
    ctx.params["title"] = f"{params.get('chapter', '')} 课堂小测"
    # 下一个节点就可以直接读取，然后就能组卷和生成答题卡了
    ctx.params["questions"] = questions
    return f"LLM 出题 {len(questions)} 道（总分 {r.get('total_score', '?')}）"

# 生成 Word 试卷：写文件、登记产物、补引用
def _build_exam_docx(ctx: TaskContext) -> str:
    # 为当前任务生成一个文件，并保存路径
    path = file_store.build_output_path(ctx.task_id, EXAM_FILE)
    # 真正调用 create_exam_docx 函数生成试卷文件
    exam_docx.create_exam_docx(ctx.params["title"], ctx.params["questions"], path)
    # 将生成的文件登记为当前任务的产物，让系统知道文件已经生成
    ctx.add_artifact("试卷", EXAM_FILE, path)
    # §4.4 装配：卷面每题的使用位置；KP 为整卷出题依据
    for i, q in enumerate(ctx.params["questions"], 1):
        if q.get("ref"):
            ctx.citations.annotate("question", q["ref"], f"{EXAM_FILE}#第{i}题")
    for ref in ctx.citations.refs("kp"):
        ctx.citations.annotate("kp", ref, f"{EXAM_FILE}#整卷出题依据")
    return f"生成试卷 {EXAM_FILE}"


# 生成 Excel 答题卡，并登记产物和逐题引用
def _build_answer_sheet(ctx: TaskContext) -> str:
    path = file_store.build_output_path(ctx.task_id, ANSWER_SHEET_FILE)
    answer_sheet.create_answer_sheet_xlsx(ctx.params["title"], ctx.params["questions"], path)
    ctx.add_artifact("答题卡", ANSWER_SHEET_FILE, path)
    # 答题卡逐题位置（与试卷同题序）
    for i, q in enumerate(ctx.params["questions"], 1):
        if q.get("ref"):
            ctx.citations.annotate("question", q["ref"], f"{ANSWER_SHEET_FILE}#第{i}题")
    return f"生成答题卡 {ANSWER_SHEET_FILE}"


# 加载预置学生答题数据，供成绩分析使用
def _load_student_answers(ctx: TaskContext) -> str:
    answers = loader.load_student_answers()
    ctx.params["student_answers"] = answers
    return f"加载预置答题 {len(answers['students'])} 名学生"


# 统计平均分、及格率等指标，并找出薄弱知识点
def _analyze_scores(ctx: TaskContext) -> str:
    result = score_analysis.analyze_scores(
        ctx.params["student_answers"], ctx.params["question_bank"]
    )
    ctx.params["stats"] = result["stats"]
    ctx.params["weak_knowledge_points"] = result["weak_knowledge_points"]
    stats = result["stats"]
    return f"平均分 {stats['avg']}，及格率 {stats['pass_rate'] * 100:.1f}%"


# 旧版本地诊断节点；当前 exam_loop 实际使用 _a2a_diagnose
def _diagnose(ctx: TaskContext) -> str:
    weak_names = [kp["name"] for kp in ctx.params["weak_knowledge_points"]]
    r = run_tool(
        "generate_diagnosis", {
            "stats": ctx.params["stats"],
            "weak_knowledge_points": weak_names,
            }
        )
    ctx.params["diagnosis"] = r
    return "生成学情诊断"


# A2A 调用外部 Agent（失败时回退本地诊断）
def _a2a_diagnose(ctx: TaskContext) -> str:
    """优先调用外部 Agent 做学情诊断；失败时回退本地 LLM，再失败则用模板兜底。

    无论成功失败都记录 a2a_metadata，便于排查。
    """
    log = task_logger("app.agent.workflow", ctx.task_id)
    weak_names = [kp["name"] for kp in ctx.params["weak_knowledge_points"]]
    stats = ctx.params["stats"]
    
    # 组装给外部 Agent 的诊断请求
    query = (
        f"EduMate学情诊断协作请求：\n"
        f"班级平均分{stats.get('avg', 'N/A')}，及格率{stats.get('pass_rate', 0)*100:.1f}%，"
        f"薄弱知识点：{', '.join(weak_names)}。\n"
        f"请基于以上数据生成针对性教学干预建议，包括：\n"
        f"1. 每个薄弱知识点的补救策略\n"
        f"2. 个性化练习推荐\n"
        f"3. 下阶段教学重点调整建议"
    )
    
    a2a_meta = {"enabled": True, "fallback_used": False, "error": None}
    
    try:
        import os as _os
        _acp = AcpSettings()
        if not _acp.trust_bundle_path:
            raise RuntimeError("A2A skipped: no trust bundle configured")
        # 出站调用使用客户端证书（不是服务端证书）
        _client_cert = _os.environ.get("ACP_CLIENT_CERT_PATH", "")
        _client_key = _os.environ.get("ACP_CLIENT_KEY_PATH", "")
        if not _client_cert or not _client_key:
            # 没配客户端证书时，退回 ACP_CERT_PATH/ACP_KEY_PATH
            _client_cert = str(_acp.cert_path) if _acp.cert_path else ""
            _client_key = str(_acp.key_path) if _acp.key_path else ""
        if not _client_cert or not _client_key:
            raise RuntimeError("A2A skipped: no client cert/key configured")
        _verify = str(_acp.trust_bundle_path)
        _cert = (_client_cert, _client_key)
        result = orchestrate_sync(
            query, 
            timeout=5.0, 
            verify=_verify, 
            cert=_cert
        )
        task_id = result.get("taskId", "")
        status = result.get("status", "")
        products_text = result.get("products_text", "")
        
        if status and status.lower() in ("completed", "success") and products_text.strip():
            # 外部 Agent 成功：用它的结果作为诊断
            ctx.params["diagnosis"] = {
                "source": "a2a_external_agent",
                "content": products_text,
                "local_fallback": False,
            }
            a2a_meta.update({
                "task_id": task_id,
                "partner_aic": result.get("raw", {}).get("_partner_aic", ""),
                "status": status,
                "fallback_used": False,
            })
            ctx.params["a2a_metadata"] = a2a_meta
            log.info("A2A diagnosis succeeded: taskId=%s status=%s", task_id, status)
            return f"A2A学情诊断完成（外部Agent，taskId={task_id[:8]}...）"
        else:
            raise ValueError(f"External Agent returned non-success: status={status}")
            
    except Exception as exc:
        # 外部 Agent 失败：回退本地诊断，不能中断工作流
        log.warning("A2A diagnosis failed (%s), falling back to local. Error: %s", type(exc).__name__, exc)
        a2a_meta.update({"fallback_used": True, "error": str(exc)})
        ctx.params["a2a_metadata"] = a2a_meta
        # 与 _diagnose 相同的本地诊断逻辑
        try:
            r = run_tool("generate_diagnosis", {
                "stats": stats,
                "weak_knowledge_points": weak_names,
            })
            ctx.params["diagnosis"] = r
            return "生成学情诊断（本地回退）"
        except Exception as fallback_exc:
            # 双重失败：外部和本地都挂了，返回安全降级结果
            # 保证满足 _build_report_pdf 对 diagnosis 结构的约定
            log.error("Local diagnosis also failed (%s). Using degraded fallback. Error: %s",
                      type(fallback_exc).__name__, fallback_exc)
            a2a_meta["fallback_error"] = str(fallback_exc)
            # 三层降级
            ctx.params["diagnosis"] = {
                "summary": "学情诊断暂不可用（外部Agent与本地LLM均失败）",
                "diagnosis": f"薄弱知识点：{', '.join(weak_names) or '无'}",
                "suggestions": ["建议教师根据课堂实际情况进行针对性辅导"],
            }
            return "生成学情诊断（降级兜底）"


# 根据成绩统计和诊断内容生成学情报告 PDF
def _build_report_pdf(ctx: TaskContext) -> str:
    path = file_store.build_output_path(ctx.task_id, REPORT_FILE)
    report_pdf.create_report_pdf(
        ctx.params["stats"], ctx.params["diagnosis"], ctx.params["weak_knowledge_points"], path
    )
    ctx.add_artifact("学情报告", REPORT_FILE, path)
    return f"生成学情报告 {REPORT_FILE}"


def _generate_lesson_plan_content(ctx: TaskContext) -> str:
    # 让 LLM 按结构化 schema 生成教案正文，结果存入 ctx.params["lesson_content"]
    topic = ctx.params.get("topic") or ctx.params.get("chapter", "")
    # 教案基于检索到的知识点生成（KP 引用已在 _fetch_knowledge 登记，
    # used_in 由 _build_lesson_plan_docx 装配）；KP 描述进 prompt 提升针对性
    kp_names = ctx.params.get("knowledge_points", [])
    kp_line = ""
    if kp_names:
        kp_line = f"请围绕以下知识点组织教学内容：{'、'.join(kp_names)}。\n"
    system = (
        "你是资深教师，请生成一份结构完整、可操作的教案。"
        "务必调用 submit_lesson_plan 工具提交结果。"
    )
    user = (
        f"{kp_line}主题：{topic}。请给出：教学目标(objectives，3 条)、教学重点(key_points)、"
        "教学难点(difficult_points)、教学过程(process，3-4 步，每步含 step 与 detail 字段)、"
        "课后作业(homework)。"
    )
    #让 LLM 按照 schema 生成指定的结构化内容
    content = structured_completion(system, user, "submit_lesson_plan", LessonPlanContent)
    ctx.params["lesson_content"] = {
        "objectives": content.objectives,
        "key_points": content.key_points,
        "difficult_points": content.difficult_points,
        "process": [(p.step, p.detail) for p in content.process],
        "homework": content.homework,
    }
    return "生成教案正文"


def _build_lesson_plan_docx(ctx: TaskContext) -> str:
    # 把教案正文渲染成 Word 文档，并标注知识点引用
    path = file_store.build_output_path(ctx.task_id, LESSON_PLAN_FILE)
    lesson_plan.create_lesson_plan_docx(
        ctx.params.get("topic", "") or ctx.params.get("chapter", ""),
        ctx.params["lesson_content"],
        path,
        kp_refs=ctx.citations.refs("kp"),  # 教案知识点标注
    )
    ctx.add_artifact("教案", LESSON_PLAN_FILE, path)
    for ref in ctx.citations.refs("kp"):
        ctx.citations.annotate("kp", ref, f"{LESSON_PLAN_FILE}#教学过程")
    return f"生成教案 {LESSON_PLAN_FILE}"


# ---------- class_diagnosis 工作流节点 ----------

# 计算诊断
def _compute_diagnosis(ctx: TaskContext) -> str:
    """确定性诊断：数据 + 掌握度 + 归因 + 真实题库推荐（无 LLM）。"""
    from backend.app.diagnosis import service as diagnosis_service

    class_id = ctx.params["class_id"]
    conn = db.connect(None)
    try:
        diagnosis = diagnosis_service.build_diagnosis(conn, class_id)
    finally:
        conn.close()
    ctx.params["diagnosis"] = diagnosis
    ctx.params["class_name"] = diagnosis["data_scope"]["class_name"]
    # 归因链 KP + 推荐题登记引用
    for c in diagnosis["chains"]:
        for kp in c["path"]:
            ctx.citations.record("kp", kp)
    for group in diagnosis["recommendations"]:
        for q in group["questions"]:
            ctx.citations.record("question", q["q_id"])
    return (f"诊断完成：覆盖 {diagnosis['data_scope']['kp_covered_count']} 个知识点，"
            f"{len(diagnosis['chains'])} 条归因链，"
            f"{sum(g['candidate_count'] for g in diagnosis['recommendations'])} 道推荐题")


# 叙事诊断
def _narrate_diagnosis(ctx: TaskContext) -> str:
    """LLM 只负责把确定性诊断结果写成自然语言；失败或无 Key 时用模板兜底。

    数字和结论由 Python 算，LLM 只负责"翻译成人话"，
    所以 LLM 失败不会让任务失败，只会降级为模板叙述。
    """
    from backend.app.diagnosis import narrate as narrate_mod

    narration = narrate_mod.narrate_diagnosis(ctx.params["diagnosis"])
    ctx.params["narration"] = narration
    return f"诊断叙述（{narration['narration_source']}）"


# 把诊断结果和叙述写成 JSON 产物
def _write_diagnosis_json(ctx: TaskContext) -> str:
    import json
    from backend.app.storage import file_store as fs

    path = fs.build_output_path(ctx.task_id, DIAGNOSIS_FILE)
    payload = {
        "diagnosis": ctx.params["diagnosis"],
        "narration": ctx.params["narration"],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    ctx.add_artifact("诊断结果", DIAGNOSIS_FILE, path)
    # 补齐引用位置
    for c in ctx.params["diagnosis"]["chains"]:
        for kp in c["path"]:
            ctx.citations.annotate("kp", kp, f"{DIAGNOSIS_FILE}#归因链")
    for group in ctx.params["diagnosis"]["recommendations"]:
        for q in group["questions"]:
            ctx.citations.annotate("question", q["q_id"], f"{DIAGNOSIS_FILE}#推荐")
    return f"生成诊断结果 {DIAGNOSIS_FILE}"


def _build_diagnosis_pdf(ctx: TaskContext) -> str:
    """排版诊断结果，不重新计算指标。"""
    from backend.app.services.diagnosis_pdf import create_diagnosis_pdf

    path = file_store.build_output_path(ctx.task_id, DIAGNOSIS_PDF_FILE)
    create_diagnosis_pdf(ctx.params["diagnosis"], ctx.params.get("narration"), path)
    ctx.add_artifact("学情诊断报告", DIAGNOSIS_PDF_FILE, path)
    # 归因链 KP 与推荐题的 used_in 装配到 PDF
    for c in ctx.params["diagnosis"]["chains"]:
        for kp in c["path"]:
            ctx.citations.annotate("kp", kp, f"{DIAGNOSIS_PDF_FILE}#归因链")
    for group in ctx.params["diagnosis"]["recommendations"]:
        for q in group["questions"]:
            ctx.citations.annotate("question", q["q_id"], f"{DIAGNOSIS_PDF_FILE}#推荐练习")
    return f"生成诊断报告 {DIAGNOSIS_PDF_FILE}"


# 组卷质检
def _critique_questions(ctx: TaskContext) -> str:
    """智能组卷质检：逐题校验，允许最多 2 轮重生成，剔除不合格题。

    全部被剔除时抛错，避免输出空试卷；预算按已耗时动态收紧。
    """
    from datetime import datetime, timezone
    from backend.app.critique.checker import DEFAULT_TIME_BUDGET_SECONDS, run_critique

    questions = ctx.params.get("questions", [])
    kp_context = "、".join(ctx.params.get("knowledge_points", [])) or "综合"
    total_score = ctx.params.get("total_score", 100)

    # 工作流剩余时间 → critique 预算（预留 ~40s 给单次调用越界/产物/收尾；解析失败用默认值）
    budget_seconds = DEFAULT_TIME_BUDGET_SECONDS
    try:
        started = ctx.steps[0].started_at if ctx.steps else None
        if started:
            elapsed = (datetime.now(timezone.utc)
                       - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds()
            budget_seconds = max(0.0, min(DEFAULT_TIME_BUDGET_SECONDS, 140.0 - elapsed))
    except Exception:
        pass

    # 历史查重需业务库 questions_fts；无表/连接失败 → 跳过历史查重（降级，不阻塞）
    conn = None
    try:
        conn = db.connect(None)
        conn.execute("SELECT 1 FROM questions_fts LIMIT 1").fetchone()
    except Exception:
        if conn is not None:
            conn.close()
        conn = None
    try:
        outcome = run_critique(questions, kp_context, conn=conn, total_score=total_score,
                               time_budget_seconds=budget_seconds)
    finally:
        if conn is not None:
            conn.close()

    path = file_store.build_output_path(ctx.task_id, CRITIQUE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(outcome["report"], ensure_ascii=False, indent=1), encoding="utf-8")
    ctx.add_artifact("质检报告", CRITIQUE_FILE, path)

    final_qs = outcome["questions"]
    # 如果全部题目都有问题，都被删掉，那就抛出异常。因为。。。总不能生成空试卷给用户吧。。
    if not final_qs:
        raise ValueError("全部题目质检未通过（已剔除），任务终止：无法生成有效试卷")
    ctx.params["questions"] = final_qs
    s = outcome["report"]["summary"]
    b = outcome["report"].get("budget") or {}
    suffix = "，预算耗尽" if b.get("budget_exhausted") else ""
    return (f"质检完成（{outcome['status']}{suffix}）：通过 {s['passed']}、剔除 {s['retired']}、"
            f"未复核 {s['unverified']}，剩 {len(final_qs)} 题")








# 下面是注册表
# 非常重要！！！因为这里确定了执行的流程！
WORKFLOW_NODES = {

    # 种子题库出卷 + 学情分析
    "exam_loop": [
        ("fetch_knowledge", _fetch_knowledge),              # 检索知识点，登记 KP 引用
        ("generate_exam", _generate_exam_seed),             # 加载种子题库，登记题目引用
        ("build_exam_docx", _build_exam_docx),              # 生成 Word 试卷
        ("build_answer_sheet", _build_answer_sheet),        # 生成 Excel 答题卡
        ("load_student_answers", _load_student_answers),    # 加载预置学生答题数据
        ("analyze_scores", _analyze_scores),                # 计算平均分、及格率、薄弱知识点
        ("diagnose", _a2a_diagnose),                        # A2A 外部诊断，失败时本地和模板兜底
        ("build_report_pdf", _build_report_pdf),            # 生成学情报告 PDF
    ],

    # 智能组卷
    "question_gen": [
        ("fetch_knowledge", _fetch_knowledge),              # 检索知识点，登记 KP 引用
        ("generate_exam", _generate_questions_llm),         # 调用 LLM 实时生成试题
        ("critique_questions", _critique_questions),        # 逐题质检，最多两轮重生成
        ("build_exam_docx", _build_exam_docx),              # 生成 Word 试卷
        ("build_answer_sheet", _build_answer_sheet),        # 生成 Excel 答题卡
    ],

    # AI 教案生成
    "lesson_plan": [
        ("fetch_knowledge", _fetch_knowledge),              # 检索知识点，登记 KP 引用
        ("generate_lesson_plan_content", _generate_lesson_plan_content),# 调用 LLM 生成结构化教案正文
        ("build_lesson_plan_docx", _build_lesson_plan_docx),# 生成 Word 教案并补充引用
    ],

    # 班级学情诊断
    "class_diagnosis": [
        ("compute_diagnosis", _compute_diagnosis),          # Python 确定性计算，生成诊断数据
        ("narrate_diagnosis", _narrate_diagnosis),          # LLM 将诊断结果转换成自然语言
        ("write_diagnosis_json", _write_diagnosis_json),    # 写入 JSON 文件
        ("build_diagnosis_pdf", _build_diagnosis_pdf),      # 生成 PDF 诊断报告
    ],
}








# 核心执行函数
# 有失败就抛出异常中止任务，然后由 run_workflow 捕获，标记任务失败
def _run_node(ctx: TaskContext, name: str, fn) -> None:
    log = task_logger("app.agent.workflow", ctx.task_id)
    # 创建 StepRecord，开始记录
    step = ctx.add_step(name)
    log.info("节点开始：%s", name)
    # 推送 SSE 事件，在前端显示节点进度
    ctx.push_event({"type": "step", "node": name, "status": STEP_RUNNING, "message": ""})
    from backend.app.tracing import collector as tracing
    from datetime import datetime, timezone

    col = None
    t0 = time.perf_counter()
    step.started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Trace 采集：节点前后包裹；采集失败只告警不阻断任务
    try:
        col = tracing.begin_node(ctx.task_id, name)
    except Exception:
        log.exception("Trace begin_node 失败（不影响执行）")
    # 执行节点并处理异常
    try:
        # 这里真正开始执行
        message = fn(ctx)
        step.status = STEP_DONE
        step.message = message or "完成"
        log.info("节点完成：%s → %s", name, step.message)
    except Exception as exc:
        # 节点失败就中止任务，将异常上抛给 run_workflow 捕获，她会中止工作流
        step.status = STEP_FAILED
        step.message = str(exc)
        log.error("节点失败：%s → %s", name, exc, exc_info=True)
        raise
    # 无论成功还是失败，都执行收尾工作
    finally:
        # 聚合本节点的 LLM 调用明细 → StepRecord（tokens/cost 缺失保留 NULL）
        step.ended_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        step.latency_ms = int((time.perf_counter() - t0) * 1000)
        try:
            ended = tracing.end_node()
            agg = tracing.aggregate(ended if ended is not None else col)
            step.tokens_in = agg["tokens_in"]
            step.tokens_out = agg["tokens_out"]
            step.cost = agg["cost"]
            step.llm_model = agg["llm_model"]
            step.usage_source = agg["usage_source"]
            step.llm_calls = agg["llm_calls"]
        except Exception:
            log.exception("Trace 聚合失败（不影响执行）")
        event = {"type": "step", "node": name, "status": step.status,
                 "message": step.message,
                 "tokens_in": step.tokens_in, "tokens_out": step.tokens_out,
                 "cost": step.cost, "latency_ms": step.latency_ms,
                 "model": step.llm_model, "usage_source": step.usage_source}
        ctx.push_event(event)
        # 持久化：每节点终态写穿透（重启后步骤可查；写失败不影响执行）
        try:
            task_store.update(ctx)
        except Exception:
            log.exception("任务步骤持久化失败（不影响执行）")


# 整个工作流测核心调度
def run_workflow(ctx: TaskContext, skip_plan: bool = False) -> None:
    """执行任务：理解任务 → 按工作流执行剩余节点。失败就中止。

    skip_plan=True：跳过 Planner（直接任务，如 class_diagnosis 已带 class_id）。
    """
    log = task_logger("app.agent.workflow", ctx.task_id)
    ctx.status = STATUS_RUNNING
    log.info("任务开始：%s", ctx.prompt[:80])
    ctx.push_event({"type": "status", "status": STATUS_RUNNING})
    task_store.update(ctx)  # 初始快照（running）
    start = time.time()
    try:
        # 先执行Planner
        if not skip_plan:
            _run_node(ctx, "understand_task", _understand_task)
        # 找对应工作流的节点
        nodes = WORKFLOW_NODES.get(ctx.workflow)
        if nodes is None:
            raise ValueError(f"未知工作流：{ctx.workflow}")
        # 执行节点，元组解包
        for name, fn in nodes:
            _run_node(ctx, name, fn)
            if time.time() - start > WORKFLOW_TIMEOUT:
                raise TimeoutError(f"任务超过 {WORKFLOW_TIMEOUT} 秒上限")
        ctx.status = STATUS_COMPLETED
        log.info("任务完成：workflow=%s 产物=%d 个", ctx.workflow, len(ctx.artifacts))
        ctx.push_event({"type": "status", "status": STATUS_COMPLETED, "error": ""})
    except Exception as exc:
        ctx.status = STATUS_FAILED
        ctx.error = str(exc)
        log.error("任务失败：%s", exc, exc_info=True)
        ctx.push_event({"type": "status", "status": STATUS_FAILED, "error": str(exc)})
    finally:
        task_store.update(ctx)  # 终态写穿透
        # 引用注入：任务收尾落盘 citations.json（成功/失败都保存）
        # 失败任务已发生的取数引用如实保留，覆盖率 100% 不可事后补链）
        try:
            path = file_store.get_outputs_dir(ctx.task_id) / "citations.json"
            ctx.citations.save(path)
        except Exception:
            log.exception("citations.json 落盘失败（不影响任务状态）")








# workflow的第一个入口
def run_task(prompt: str) -> TaskContext:
    """创建任务并同步执行，供 CLI 和测试使用。"""
    ctx = task_store.create(prompt)
    run_workflow(ctx)
    return ctx

# workflow的第二个入口
def run_class_diagnosis_task(class_id: str) -> TaskContext:
    """创建班级诊断任务并同步执行；已带 class_id，跳过 Planner。"""
    ctx = task_store.create(f"班级诊断：{class_id}")
    ctx.workflow = "class_diagnosis"
    ctx.params = {"class_id": class_id}
    run_workflow(ctx, skip_plan=True)
    return ctx
