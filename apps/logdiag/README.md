# LogDiag Agent — 智能日志运维诊断 Agent

> 在 mini-agent 内核（`loop/`、`mcp/`、`eval/`）之上长出的**应用层**：把一段报错日志，
> 经过「规则解析 → 故障知识库 RAG 检索 →（W2）多智能体沙箱诊断」输出结构化根因报告。
> 目标是端到端、可在线演示、有可复现评测指标的实际项目，而不是又一个调 API 的 demo。

## 架构与复用关系

```
原始日志
  │
  ▼
parser.py        纯规则提取确定性事实（异常类型/组件/堆栈首帧/时间窗），零网络、可离线单测
  │
  ▼
knowledge.py     故障知识库 RAG：百炼向量召回（语义）+ 关键词召回（确定性兜底），融合去重
  │                无 API key / 网络失败时自动降级为纯关键词召回，服务不挂
  ▼
report.py        Pydantic 结构化报告 schema（fail-closed，字段缺失即校验失败）
  │
  ▼
api/main.py      FastAPI 暴露 POST /diagnose、GET /health
  │
  └──（W2 接入）run_agent + sandbox + dispatch_workers 做多智能体根因推理
```

**复用的内核模块（不重写）**：`loop/rag_demo.py`（embedding/cosine 思路）、`loop/sandbox.py`（W2 安全执行诊断命令）、
`loop/mini_agent.py` 的 `run_agent`/`dispatch_workers`（W2 编排）、`loop/tracer.py`（W2 诊断过程 trace）。

## 目录

```
apps/logdiag/
├── parser.py                 # 日志规则解析 + 检索 query 构造
├── knowledge.py              # 知识库加载、向量/关键词融合检索
├── report.py                 # 诊断报告 Pydantic schema
├── api/main.py               # FastAPI 服务
├── data/kb/fault_knowledge.json  # 16 条高频故障案例（现象/根因/排查命令/修复）
├── test_parser.py            # 12 个离线单测
├── test_knowledge.py         # 8 个离线单测
└── eval_logdiag/             # W3：诊断评测集与指标（待建）
```

## 运行

```bash
cd mini-agent
# 依赖已在 requirements.txt（fastapi、uvicorn）
.venv/bin/python -m uvicorn apps.logdiag.api.main:app --host 127.0.0.1 --port 8011

# 健康检查
curl http://127.0.0.1:8011/health
# 诊断
curl -X POST http://127.0.0.1:8011/diagnose -H "Content-Type: application/json" \
  -d '{"raw_log":"java.lang.OutOfMemoryError: Java heap space ...","top_k":3}'

# 离线测试（不依赖网络/LLM）
.venv/bin/python apps/logdiag/test_parser.py
.venv/bin/python apps/logdiag/test_knowledge.py
```

向量召回复用 `loop/.env` 的 `DASHSCOPE_API_KEY`（已 gitignore）。无 key 时自动降级关键词召回，
`GET /health` 的 `vector_available` 字段可观察当前模式。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 服务状态、知识库条数、向量召回是否可用 |
| POST | `/diagnose` | 入参 `{raw_log, top_k}`，返回结构化报告 + 检索 trace |

## 进度

- [x] **W1（完成 2026-11-25）**：parser（17 类异常规则）、16 条故障知识库、双层 RAG（向量+关键词降级）、
      FastAPI 服务、报告 schema、20 个离线单测全绿、端到端 curl 验证通过
      - 实测修复：百炼 embedding 单批上限 10 条，知识库 16 条需分片请求
- [ ] **W2**：诊断工具集接 sandbox、三 worker 编排（采集/分析/建议）、Streamlit UI + trace 可视化
- [ ] **W3**：Docker、云部署、eval_logdiag 评测集与命中率/耗时指标、双语 README

## 设计原则（面试可讲的 trade-off）

1. **规则与推理分层**：parser 只提取确定事实不猜根因，根因交给 RAG+LLM，避免规则层幻觉。
2. **优雅降级**：embedding/网络任何环节失败都回落到确定性关键词召回，诊断服务不因模型侧故障不可用。
3. **结构化 fail-closed**：报告用 Pydantic 约束，LLM 输出不合规即报错，不让自由文本污染下游。
4. **安全前置（W2）**：诊断命令默认走 OS 沙箱（禁网、最小可写、fail-closed），Agent 不裸跑 shell。
