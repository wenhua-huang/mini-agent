"""knowledge.py — 故障知识库 RAG 层。

复用内核思路（参考 loop/rag_demo.py 的 embedding + 余弦 Top-K），但做两点工程化改造：
1. 语料来自 data/kb/fault_knowledge.json（结构化故障案例，而非硬编码 DOCS）；
2. 检索分两层：
   - 离线关键词召回（deterministic，无网络也能跑、可单测、保证基础命中）；
   - 在线向量召回（百炼 text-embedding-v3，环境就绪时启用，提升语义泛化）。
两层结果融合后取 Top-K。这样无 API key 时服务仍可用，不会因为 embedding 挂了整条诊断链路失败。
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import List, Optional, Tuple

KB_PATH = Path(__file__).parent / "data" / "kb" / "fault_knowledge.json"
DEFAULT_TOP_K = 3


def load_knowledge_base(path: Optional[Path] = None) -> List[dict]:
    """加载故障知识库 JSON。"""
    p = path or KB_PATH
    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"知识库格式错误，期望 list：{p}")
    return data


def _entry_text(entry: dict) -> str:
    """把一条故障案例拼成可检索文本（现象+根因+关键词）。"""
    return " ".join([
        entry.get("category", ""),
        entry.get("symptom", ""),
        entry.get("root_cause", ""),
        " ".join(entry.get("keywords", [])),
    ]).lower()


def keyword_score(query: str, entry: dict) -> int:
    """确定性关键词命中分：查询词在案例文本里命中几个词（离线可测，不依赖模型）。"""
    q = query.lower()
    text = _entry_text(entry)
    # 查询按空格/常见分隔切成 token，统计命中
    tokens = [t for t in __import__("re").split(r"[\s,，.。:：/]+", q) if len(t) >= 2]
    score = 0
    for tok in tokens:
        if tok in text:
            score += 1
    # 关键词表加权（专家标注的词更权威）
    for kw in entry.get("keywords", []):
        if kw.lower() in q:
            score += 2
    return score


def keyword_retrieve(query: str, kb: List[dict], k: int = DEFAULT_TOP_K) -> List[Tuple[int, dict]]:
    """离线关键词召回，返回 (score, entry) 列表，按分降序，过滤 0 分。"""
    scored = [(keyword_score(query, e), e) for e in kb]
    scored = [(s, e) for s, e in scored if s > 0]
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:k]


# ── 在线向量召回（惰性初始化，无 key/无网络时优雅降级）────────────────────
class VectorIndex:
    """百炼 embedding 向量索引；构建失败或未配置时 available=False，调用方走纯关键词召回。"""

    def __init__(self, kb: List[dict]):
        self.kb = kb
        self.vectors: List[List[float]] = []
        self.available = False
        self._client = None
        self._model = "text-embedding-v3"

    def build(self) -> bool:
        """尝试建向量库。成功返回 True；环境不具备返回 False（不抛异常，保证服务可用）。"""
        try:
            from dotenv import load_dotenv
            from openai import OpenAI

            # 复用 loop/.env 的百炼配置
            env_path = Path(__file__).resolve().parents[2] / "loop" / ".env"
            load_dotenv(env_path)
            api_key = os.getenv("DASHSCOPE_API_KEY")
            base_url = os.getenv("DASHSCOPE_BASE_URL")
            if not api_key:
                return False
            self._client = OpenAI(api_key=api_key, base_url=base_url)
            texts = [_entry_text(e) for e in self.kb]
            # 百炼 text-embedding 单批上限 10 条，分片请求后按序拼回
            self.vectors = []
            batch_size = 10
            for i in range(0, len(texts), batch_size):
                chunk = texts[i:i + batch_size]
                resp = self._client.embeddings.create(model=self._model, input=chunk)
                self.vectors.extend(d.embedding for d in resp.data)
            self.available = len(self.vectors) == len(self.kb)
            return self.available
        except Exception as exc:  # 网络/配额/配置任何问题都降级
            print(f"[knowledge] 向量索引构建失败，降级为关键词召回：{type(exc).__name__}: {exc}")
            self.available = False
            return False

    @staticmethod
    def _cosine(a: List[float], b: List[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(y * y for y in b))
        return dot / (na * nb + 1e-9)

    def query(self, question: str, k: int = DEFAULT_TOP_K) -> List[Tuple[float, dict]]:
        if not self.available:
            return []
        qv = self._client.embeddings.create(model=self._model, input=[question]).data[0].embedding if self._client else None
        if qv is None:
            return []
        scored = sorted(
            ((self._cosine(qv, vec), e) for vec, e in zip(self.vectors, self.kb)),
            key=lambda x: x[0], reverse=True,
        )
        return scored[:k]


def retrieve(query: str, kb: Optional[List[dict]] = None,
             vector_index: Optional[VectorIndex] = None,
             k: int = DEFAULT_TOP_K) -> List[dict]:
    """融合检索：向量召回（若可用）+ 关键词召回，按案例 id 去重保序后取 Top-K。

    返回案例 dict 列表（不带内部分数），供上层拼 prompt / 出报告。
    """
    kb = kb if kb is not None else load_knowledge_base()
    fused: List[dict] = []
    seen_ids = set()

    # 向量召回优先（语义泛化）
    if vector_index is not None and vector_index.available:
        for _, entry in vector_index.query(query, k=k):
            if entry["id"] not in seen_ids:
                seen_ids.add(entry["id"])
                fused.append(entry)

    # 关键词补召回（保证确定性命中，兜底）
    for _, entry in keyword_retrieve(query, kb, k=k):
        if entry["id"] not in seen_ids:
            seen_ids.add(entry["id"])
            fused.append(entry)

    return fused[:k]


def format_context(entries: List[dict]) -> str:
    """把召回案例格式化成给 LLM 的参考资料块。"""
    blocks = []
    for i, e in enumerate(entries, 1):
        blocks.append(
            f"[案例 {i} | {e.get('category','')} | id={e.get('id','')}]\n"
            f"现象：{e.get('symptom','')}\n"
            f"根因：{e.get('root_cause','')}\n"
            f"排查命令：{e.get('diagnose_commands','')}\n"
            f"修复建议：{e.get('fix','')}"
        )
    return "\n\n".join(blocks)
