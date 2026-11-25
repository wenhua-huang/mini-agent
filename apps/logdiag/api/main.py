"""main.py — LogDiag Agent 的 FastAPI 服务层。

W1 闭环：POST /diagnose 接收原始日志 → parser 提取事实 → knowledge 检索相似故障 →
返回结构化报告（推理字段 W2 接入 run_agent 后填充）。

启动（在 mini-agent 根目录）：
    .venv/bin/uvicorn apps.logdiag.api.main:app --reload --port 8000
或：
    .venv/bin/python -m apps.logdiag.api.main
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

# 让 apps/logdiag 下的兄弟模块（parser/knowledge/report）可被 import
APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import knowledge  # noqa: E402
import parser as log_parser  # noqa: E402
from report import DiagnosisReport, KnowledgeHit  # noqa: E402

MAX_LOG_CHARS = 50_000  # 单次诊断日志上限，防止超大输入打爆内存/上下文

app = FastAPI(
    title="LogDiag Agent API",
    description="智能日志运维诊断 Agent：日志解析 + 故障知识库 RAG（W2 起接入多智能体根因推理）",
    version="0.1.0",
)

# 启动时加载知识库；向量索引惰性构建（环境就绪才启用，否则纯关键词召回）
_kb: list = []
_vector_index: Optional[knowledge.VectorIndex] = None


@app.on_event("startup")
def _startup() -> None:
    global _kb, _vector_index
    _kb = knowledge.load_knowledge_base()
    _vector_index = knowledge.VectorIndex(_kb)
    # 尝试建向量索引；失败自动降级，不阻断服务启动
    if _vector_index.build():
        print(f"[startup] 向量索引就绪，知识库 {len(_kb)} 条")
    else:
        print(f"[startup] 向量索引未启用，降级关键词召回，知识库 {len(_kb)} 条")


class DiagnoseRequest(BaseModel):
    raw_log: str = Field(..., description="原始报错日志文本")
    top_k: int = Field(default=3, ge=1, le=8)


class DiagnoseResponse(BaseModel):
    report: DiagnosisReport
    trace: dict = Field(default_factory=dict, description="诊断过程元信息（W2 接 tracer span）")


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "kb_size": len(_kb),
        "vector_available": bool(_vector_index and _vector_index.available),
        "version": app.version,
    }


@app.post("/diagnose", response_model=DiagnoseResponse)
def diagnose(req: DiagnoseRequest) -> DiagnoseResponse:
    raw = req.raw_log or ""
    if not raw.strip():
        raise HTTPException(status_code=400, detail="raw_log 不能为空")

    truncated = len(raw) > MAX_LOG_CHARS
    raw = raw[:MAX_LOG_CHARS]

    # 1. 规则解析：确定性事实
    fact = log_parser.parse_log(raw)
    query = log_parser.build_search_query(fact)

    # 2. 知识检索：向量（若可用）+ 关键词融合
    entries = knowledge.retrieve(query, kb=_kb, vector_index=_vector_index, k=req.top_k)
    hits = [
        KnowledgeHit(
            id=e["id"], category=e["category"], symptom=e["symptom"],
            root_cause=e["root_cause"], diagnose_commands=e.get("diagnose_commands", ""),
            fix=e.get("fix", ""),
        )
        for e in entries
    ]

    report = DiagnosisReport(
        exception_type=fact.exception_type,
        component=fact.component,
        error_message=fact.error_message,
        first_stack_frame=fact.first_stack_frame,
        components=fact.components,
        time_window=fact.time_window,
        search_query=query,
        knowledge_hits=hits,
        retrieval_mode="vector+keyword" if (_vector_index and _vector_index.available) else "keyword",
        agent_enabled=False,  # W2 接入 run_agent 后置 True
        raw_log_length=fact.raw_length,
        truncated=truncated,
    )
    trace = {
        "stage": "W1-parse+retrieve",
        "matched_rules": fact.matched_rules,
        "hit_ids": [h.id for h in hits],
    }
    return DiagnoseResponse(report=report, trace=trace)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "apps.logdiag.api.main:app" if "apps" in str(APP_DIR) else "main:app",
        host="127.0.0.1", port=int(os.getenv("LOGDIAG_PORT", "8000")),
        reload=False,
    )
