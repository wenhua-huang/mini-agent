"""report.py — 结构化诊断报告 schema（Pydantic）。

W1 先定义报告结构；W2 接入 Agent 后由 LLM 填充根因推理部分。
用 schema 约束输出是为了 fail-closed：字段缺失/类型错直接校验失败，
不让自由文本流到下游（与内核 compaction 的 structured 策略同一思路）。
"""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class KnowledgeHit(BaseModel):
    """检索命中的历史故障案例。"""
    id: str
    category: str
    symptom: str
    root_cause: str
    diagnose_commands: str = ""
    fix: str = ""


class DiagnosisReport(BaseModel):
    """一次日志诊断的完整输出。W1 阶段 root_cause/confidence 留空待 W2 Agent 补。"""
    # 输入侧确定性事实（parser 产出）
    exception_type: Optional[str] = None
    component: Optional[str] = None
    error_message: Optional[str] = None
    first_stack_frame: Optional[str] = None
    components: List[str] = Field(default_factory=list)
    time_window: List[str] = Field(default_factory=list)
    search_query: str = ""

    # 知识检索侧
    knowledge_hits: List[KnowledgeHit] = Field(default_factory=list)
    retrieval_mode: str = "keyword"  # keyword / vector+keyword

    # 推理侧（W2 由 Agent 填充，W1 显式留空，诚实标注未启用）
    root_cause_hypothesis: Optional[str] = None
    evidence: List[str] = Field(default_factory=list)
    fix_suggestion: Optional[str] = None
    confidence: Optional[float] = None
    agent_enabled: bool = False

    # 元信息
    raw_log_length: int = 0
    truncated: bool = False
