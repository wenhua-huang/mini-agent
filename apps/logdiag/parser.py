"""parser.py — 日志解析器（纯规则，零网络依赖，可离线单测）。

职责：把一段原始报错日志，提取成结构化「故障事实」：
  - 异常/错误类型（Java 异常类、OOM、超时、连接拒绝等）
  - 错误关键信息（异常 message 首行、堆栈首帧）
  - 涉及组件（MySQL/Redis/Kafka/HTTP/磁盘/线程池…）
  - 时间窗（日志里出现的时间戳，取首尾）

设计取舍：先用规则把「确定能提取的事实」抽干净，再交给 RAG/Agent 做根因推理。
规则层不猜根因（避免幻觉），只做信号识别——根因是上层知识检索 + LLM 的活。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from typing import List, Optional


# ── 异常类型识别表：正则 → (标准化类型, 涉及组件) ─────────────────────────
# 顺序敏感：更具体的规则放前面（如 OutOfMemoryError 要先于通用 Error）
EXCEPTION_RULES = [
    (r"java\.lang\.OutOfMemoryError|OutOfMemoryError:\s*Java heap space|GC overhead limit",
     ("OOM 堆内存溢出", "JVM")),
    (r"OutOfMemoryError:\s*Metaspace|Metaspace",
     ("OOM 元空间溢出", "JVM")),
    (r"OutOfMemoryError:\s*unable to create new native thread",
     ("无法创建 native 线程", "JVM/操作系统")),
    (r"java\.net\.ConnectException|Connection refused",
     ("连接被拒绝", "网络/下游服务")),
    (r"java\.net\.SocketTimeoutException|Read timed out|connect timed out",
     ("Socket 超时", "网络/下游服务")),
    (r"com\.mysql\.jdbc|MySQLSyntaxErrorException|Communications link failure|Deadlock found",
     ("MySQL 数据库异常", "MySQL")),
    (r"redis\.clients\.jedis\.exceptions|RedisConnectionFailureException|NOAUTH|WRONGTYPE",
     ("Redis 异常", "Redis")),
    (r"org\.apache\.kafka|KafkaException|NotLeaderForPartition|ConsumerCoordinator",
     ("Kafka 异常", "Kafka")),
    (r"java\.util\.concurrent\.RejectedExecutionException",
     ("线程池拒绝任务", "线程池")),
    (r"java\.lang\.NullPointerException",
     ("空指针异常 NPE", "应用")),
    (r"java\.lang\.StackOverflowError",
     ("栈溢出（递归过深）", "JVM")),
    (r"org\.springframework\.dao\.DuplicateKeyException|Duplicate entry",
     ("唯一键冲突", "MySQL")),
    (r"java\.sql\.SQLException|SQLTransientConnectionException|HikariPool.*Connection is not available",
     ("SQL/连接池异常", "数据库连接池")),
    (r"No space left on device|Disk quota exceeded",
     ("磁盘空间不足", "操作系统/存储")),
    (r"Too many open files|EMFILE",
     ("文件句柄耗尽", "操作系统")),
    (r"SSLHandshakeException|PKIX path building failed",
     ("SSL/TLS 握手失败", "网络/证书")),
    (r"502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout",
     ("网关错误", "网关/下游服务")),
]

# 组件关键词（用于在没有明确异常类时，从自由文本里兜底识别）
COMPONENT_KEYWORDS = {
    "MySQL": ["mysql", "jdbc", "hikari", "druid", "deadlock", "sql"],
    "Redis": ["redis", "jedis", "lettuce", "redisson"],
    "Kafka": ["kafka", "broker", "partition", "consumer", "producer"],
    "HTTP服务": ["http", "https", "resttemplate", "feign", "502", "503", "504"],
    "磁盘/存储": ["disk", "no space", "inode", "磁盘"],
    "线程池": ["threadpool", "rejected", "pool size", "线程池"],
    "JVM": ["heap", "gc", "metaspace", "jvm", "堆栈"],
}

# 常见日志时间戳：2026-11-25 13:01:22 / 2026-11-25T13:01:22 / Nov 25 13:01:22
TIMESTAMP_PATTERNS = [
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?",
    r"[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}",
]

# 堆栈首帧：at 包名.类名.方法(文件:行)
STACK_FRAME_RE = re.compile(r"^\s*at\s+([\w$./]+)\(([\w$.]+:\d+)\)", re.MULTILINE)
# 异常 message 首行：异常类: 描述
EXC_MESSAGE_RE = re.compile(r"((?:[\w.]*(?:Exception|Error))[^:\n]*(?::\s*([^\n]+))?)")


@dataclass
class LogFact:
    """从日志里提取的确定性事实（不包含根因推断）。"""
    exception_type: Optional[str] = None          # 标准化异常类型
    component: Optional[str] = None               # 主要涉及组件
    error_message: Optional[str] = None           # 异常首行原文
    first_stack_frame: Optional[str] = None       # 首个业务堆栈帧
    components: List[str] = field(default_factory=list)   # 全部命中组件（去重保序）
    time_window: List[str] = field(default_factory=list)  # [最早, 最晚]
    matched_rules: List[str] = field(default_factory=list)
    raw_length: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _find_timestamps(text: str) -> List[str]:
    found: List[str] = []
    for pat in TIMESTAMP_PATTERNS:
        found.extend(re.findall(pat, text))
    # 去重保序
    seen, uniq = set(), []
    for t in found:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _detect_components(text: str) -> List[str]:
    low = text.lower()
    hits = []
    for comp, kws in COMPONENT_KEYWORDS.items():
        if any(kw in low for kw in kws):
            hits.append(comp)
    return hits


def parse_log(raw_log: str) -> LogFact:
    """解析一段原始日志，返回结构化 LogFact。空输入返回空事实（不抛异常）。"""
    fact = LogFact(raw_length=len(raw_log or ""))
    if not raw_log or not raw_log.strip():
        return fact

    # 1. 异常类型（第一条命中的具体规则为主）
    for pattern, (exc_type, component) in EXCEPTION_RULES:
        if re.search(pattern, raw_log, re.IGNORECASE):
            fact.exception_type = exc_type
            fact.component = component
            fact.matched_rules.append(exc_type)
            break

    # 2. 异常 message 首行
    m = EXC_MESSAGE_RE.search(raw_log)
    if m:
        fact.error_message = m.group(1).strip()[:300]

    # 3. 堆栈首帧（取第一个 at 帧；过滤 JDK 自身帧优先找业务帧在 W2 增强）
    sf = STACK_FRAME_RE.search(raw_log)
    if sf:
        fact.first_stack_frame = f"{sf.group(1)} ({sf.group(2)})"

    # 4. 组件识别（规则命中的组件 + 关键词兜底，合并去重）
    comps = _detect_components(raw_log)
    if fact.component and fact.component not in comps:
        comps.insert(0, fact.component)
    fact.components = comps

    # 5. 时间窗
    ts = _find_timestamps(raw_log)
    if ts:
        fact.time_window = [ts[0], ts[-1]] if len(ts) > 1 else [ts[0]]

    return fact


def build_search_query(fact: LogFact) -> str:
    """把 LogFact 拼成给 RAG 检索用的查询串（异常类型 + 组件 + 错误关键词）。"""
    parts = [p for p in [fact.exception_type, fact.component] if p]
    if fact.error_message:
        # 只取异常类名部分，避免把长 message/变量值带进检索
        head = fact.error_message.split(":")[0].strip()
        if head:
            parts.append(head)
    return " ".join(parts) if parts else "未知故障"
