"""LogDiag Agent — 智能日志运维诊断应用。

在 mini-agent 内核（loop/）之上长出来的应用层：
  parser    日志解析（纯规则，离线可测，不调 LLM）
  knowledge 故障知识库 RAG（复用 loop/rag_demo 的 embedding/cosine）
  tools     诊断工具集（W2 接 run_agent + sandbox）
  report    结构化诊断报告 schema
  api       FastAPI 服务
"""
__version__ = "0.1.0"
