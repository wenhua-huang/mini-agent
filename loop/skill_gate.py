"""
skill_gate.py — SkillSpector 安全扫描闸门（安装/接入前门禁）

定位：
  在 mini-agent 真正【信任】一个外部 skill 或 MCP server 之前，先调用独立安装的
  NVIDIA SkillSpector CLI 做静态安全扫描，按风险分给出 allow / deny / ask 三态决策。
  与 permission.py 的 check_permission 同一套范式，可无缝嵌入现有闸门链。

为什么用子进程而不是 import：
  1. 版本鸿沟：mini-agent 是 Python 3.9，SkillSpector 要求 3.12+，无法同进程导入。
  2. 安全隔离：扫描器要解析/词法分析【不可信】的第三方代码，放进独立进程，
     即使扫描器自身解析恶意样本出问题，也炸不到 agent 主进程（故障隔离）。
  3. 依赖隔离：langgraph / yara-python 等重依赖不污染 mini-agent 的轻量 venv。

fail-closed 原则（与 safety/permission 一致）：
  - 扫描器二进制缺失、子进程崩溃、输出解析失败、超时 → 默认不信任。
  - strict=True（默认）时上述情况 deny；strict=False 时降级 ask（交人决定），
    绝不静默放行。

纯标准库实现，Python 3.9 兼容（subprocess/json/pathlib/hashlib/functools）。
"""
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Optional, Tuple

# ──────────────────────────────────────────────────────────────────────────
# 配置（可用环境变量覆盖，便于在不改代码的情况下调整）
# ──────────────────────────────────────────────────────────────────────────

# SkillSpector 可执行文件：优先环境变量，否则用已知的独立 venv 路径，
# 最后退回 PATH 里的 skillspector 命令。
_DEFAULT_CANDIDATES = (
    os.path.expanduser("~/hermes_learn_partner/SkillSpector/.venv/bin/skillspector"),
)
# 风险阈值（对齐 SkillSpector 官方 bands）：
#   0-20 LOW / 21-50 MEDIUM / 51-80 HIGH / 81-100 CRITICAL
# RISK_THRESHOLD=50：超过即 DO NOT INSTALL。
DENY_THRESHOLD = int(os.environ.get("SKILL_GATE_DENY_THRESHOLD", "50"))
ASK_THRESHOLD = int(os.environ.get("SKILL_GATE_ASK_THRESHOLD", "20"))
# 单次扫描最长时间（秒）。扫描器自身默认工作流上限 1080s，这里收得更紧。
SCAN_TIMEOUT = int(os.environ.get("SKILL_GATE_TIMEOUT", "120"))

Decision = Tuple[str, ...]  # ("allow",) / ("deny", reason) / ("ask", prompt)


def _resolve_scanner() -> Optional[str]:
    """找到可用的 skillspector 可执行文件，找不到返回 None。"""
    env_path = os.environ.get("SKILLSPECTOR_BIN")
    if env_path and Path(env_path).is_file() and os.access(env_path, os.X_OK):
        return env_path
    for cand in _DEFAULT_CANDIDATES:
        if Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    found = shutil.which("skillspector")
    return found  # 可能为 None


def _fingerprint_target(target: Path) -> str:
    """对扫描目标算一个内容指纹，用于缓存（文件变了就重扫）。

    目录：对其中所有文件的 (相对路径, 大小, mtime_ns) 排序后哈希，
    不读文件内容，避免大目录扫描过慢；单文件直接哈希内容。
    """
    h = hashlib.sha256()
    if target.is_file():
        h.update(target.read_bytes())
        return h.hexdigest()[:16]
    if target.is_dir():
        entries = []
        for p in sorted(target.rglob("*")):
            if p.is_file() and ".venv" not in p.parts and "__pycache__" not in p.parts:
                st = p.stat()
                entries.append(f"{p.relative_to(target)}|{st.st_size}|{st.st_mtime_ns}")
        h.update("\n".join(entries).encode("utf-8", "replace"))
        return h.hexdigest()[:16]
    # 路径不存在时退化为路径本身的哈希（后续 fail-closed 会拦）
    h.update(str(target).encode("utf-8"))
    return h.hexdigest()[:16]


# 进程内缓存：{目标绝对路径: (指纹, decision)}。同一内容不重复扫，省时间。
_CACHE: dict = {}


def _verdict_from_score(score: int, severity: str, recommendation: str,
                        target: Path) -> Decision:
    """把 SkillSpector 的 0-100 风险分映射成 allow/ask/deny。"""
    if score > DENY_THRESHOLD:
        return ("deny",
                f"SkillSpector 扫描 {target.name} 风险分 {score}/100（{severity}，"
                f"{recommendation}），超过阻断阈值 {DENY_THRESHOLD}，禁止接入。"
                "请人工复核报告后再决定。")
    if score > ASK_THRESHOLD:
        return ("ask",
                f"SkillSpector 扫描 {target.name} 风险分 {score}/100（{severity}），"
                f"处于谨慎区间（{ASK_THRESHOLD}-{DENY_THRESHOLD}），是否仍要接入？")
    return ("allow",)


def scan_skill(
    target: str,
    approver: Optional[Callable[[str, dict], bool]] = None,
    *,
    strict: bool = True,
    use_cache: bool = True,
    extra_args: Optional[list] = None,
) -> Decision:
    """扫描一个 skill / 代码目录 / MCP server 源码目录，返回三态决策。

    参数：
      target     : 本地目录或文件路径（Git/URL 场景应先 clone 到临时目录再传入）。
      approver   : ask 时调用的人工审批函数，签名同 permission.py 的 Approver。
      strict     : True（默认）扫描器不可用/出错即 deny；False 降级 ask。
      use_cache  : 同一内容指纹命中缓存则直接复用上次决策。
      extra_args : 透传给 skillspector 的额外参数（如 ["--recursive"]）。

    返回：
      ("allow",) | ("deny", reason) | ("ask", prompt)
      注意：ask 且提供了 approver 时，本函数会立即问人并收敛成 allow/deny，
      行为与 permission.check_permission 保持一致。
    """
    path = Path(target).expanduser().resolve()
    scanner = _resolve_scanner()

    # ──  fail-closed 0：目标本身不存在 ──
    if not path.exists():
        return ("deny", f"扫描目标不存在：{path}（fail-closed，拒绝接入）")

    # ──  缓存检查 ──
    fp = _fingerprint_target(path)
    cache_key = str(path)
    if use_cache and cache_key in _CACHE:
        old_fp, old_decision = _CACHE[cache_key]
        if old_fp == fp:
            return old_decision

    # ──  fail-closed 1：扫描器不可用 ──
    if scanner is None:
        msg = (f"SkillSpector 扫描器不可用，无法验证 {path.name} 的安全性。")
        if strict:
            return ("deny", msg + "（strict 模式 fail-closed，拒绝接入）")
        if approver is None:
            return ("ask", msg + "是否在未扫描的情况下手动批准接入？")
        return ("allow",) if approver("skill_gate", {"target": str(path)}) else \
            ("deny", msg + " 用户未批准。")

    # ──  调用独立扫描器子进程（纯静态，--no-llm，不花 API 额度）──
    cmd = [scanner, "scan", str(path), "--no-llm", "--format", "json"]
    if extra_args:
        cmd.extend(extra_args)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=SCAN_TIMEOUT,
            # 清空 PYTHONPATH，避免宿主环境污染扫描器的 3.12 解释器（与 sandbox.py 同思路）
            env={**os.environ, "PYTHONPATH": ""},
        )
    except subprocess.TimeoutExpired:
        msg = f"扫描 {path.name} 超时（>{SCAN_TIMEOUT}s），fail-closed。"
        return ("deny", msg) if strict else ("ask", msg + " 是否手动批准？")
    except OSError as e:
        msg = f"启动扫描器失败：{type(e).__name__}: {e}，fail-closed。"
        return ("deny", msg) if strict else ("ask", msg)

    # ──  解析报告：扫描器对高危目标可能返回非零退出码，但报告仍落 stdout ──
    report = _extract_json(proc.stdout)
    if report is None:
        msg = (f"扫描器输出无法解析（exit={proc.returncode}），fail-closed。"
               f"stderr: {proc.stderr[:200]}")
        return ("deny", msg) if strict else ("ask", msg)

    # 递归/聚合报告（multi_skill）与单技能报告结构不同，做兼容
    ra = report.get("risk_assessment")
    if ra is None and "max_risk_score" in report:
        ra = {
            "score": report["max_risk_score"],
            "severity": report.get("risk_severity", "UNKNOWN"),
            "recommendation": report.get("risk_recommendation", ""),
        }
    if ra is None:
        msg = "扫描报告缺少 risk_assessment 字段，fail-closed。"
        return ("deny", msg) if strict else ("ask", msg)

    decision = _verdict_from_score(
        int(ra.get("score", 100)),
        str(ra.get("severity", "UNKNOWN")),
        str(ra.get("recommendation", "")),
        path,
    )

    # ask 且给了 approver：立刻收敛成 allow/deny
    if decision[0] == "ask" and approver is not None:
        approved = approver("skill_gate", {"target": str(path), "risk": ra})
        decision = ("allow",) if approved else \
            ("deny", f"用户未批准接入 {path.name}。")

    if use_cache:
        _CACHE[cache_key] = (fp, decision)
    return decision


def _extract_json(stdout: str) -> Optional[dict]:
    """从扫描器 stdout 中取出 JSON 报告（前面可能混有进度行）。"""
    if not stdout:
        return None
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        pass
    # 退化：找到第一个 '{' 到最后一个 '}' 的子串再试
    start, end = stdout.find("{"), stdout.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(stdout[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


def clear_cache() -> None:
    """清空扫描决策缓存（测试用 / 强制重扫）。"""
    _CACHE.clear()
