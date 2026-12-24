"""
Supervisor 共享 state 与子 Agent 交接协议（Pydantic）。

- Evidence / SubTask / SubResult / Budget / AdminState：子 Agent 只回结构化 SubResult
- verify_citations：汇总后的引用校验（识别 [E1] / Q 开头的 query_id / kb:citation）
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

AGENT_DATA_OPS = "data_ops"
AGENT_CUSTOMER_INTERNAL = "customer_service_internal"
ALLOWED_AGENTS = (AGENT_DATA_OPS, AGENT_CUSTOMER_INTERNAL)

MAX_SUBCALLS = 3

EvidenceType = Literal["kb", "sql", "tool"]
SubStatus = Literal["ok", "error", "timeout"]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Evidence(BaseModel):
    """一条可引用的证据；id 由 Supervisor 统一分配为 E1/E2/...。"""

    id: str = ""
    type: EvidenceType
    source: str = ""  # kb 为 citation；sql 为 query_id；tool 为工具名
    snippet_or_rows: str = ""
    created_at: str = Field(default_factory=_now)


class SubTask(BaseModel):
    """主管拆给子 Agent 的一个子任务。"""

    task_id: str
    agent: str
    instruction: str
    context_ref: str = ""


class SubResult(BaseModel):
    """子 Agent 的唯一返回值（摘要 + 证据），不返回完整对话。"""

    task_id: str
    agent: str
    status: SubStatus = "ok"
    summary: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    error: str = ""
    query_ids: list[str] = Field(default_factory=list)
    action_ids: list[str] = Field(default_factory=list)
    turns: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class Budget(BaseModel):
    """单次请求的调度预算：最多 3 次子 Agent 调用 + 累计 token。"""

    max_subcalls: int = MAX_SUBCALLS
    calls_used: int = 0
    tokens_used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_subcalls - self.calls_used)


class AdminState(BaseModel):
    """主管图共享 state：节点只返回需要更新的字段。"""

    request_id: str
    session_id: str
    user_id: str
    question: str
    history: list[dict[str, str]] = Field(default_factory=list)

    # 路由结果：direct | delegate | synthesize
    decision: str = ""
    decision_reason: str = ""
    pending_subtasks: list[SubTask] = Field(default_factory=list)
    subtasks: list[SubTask] = Field(default_factory=list)
    router_failed: bool = False

    # 调度结果与证据
    results: list[SubResult] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)

    final_answer: str = ""
    citations: list[str] = Field(default_factory=list)
    degraded: bool = False
    degrade_reason: str = ""

    model: str = ""
    usage_prompt_tokens: int = 0
    usage_completion_tokens: int = 0
    budget: Budget = Field(default_factory=Budget)


# ---------------------------------------------------------------------------
# 引用校验
# ---------------------------------------------------------------------------

_QUERY_ID_RE = re.compile(r"\bQ[0-9A-F]{8,20}\b")
_KB_CITATION_RE = re.compile(r"kb:[A-Za-z0-9_\-./#\u4e00-\u9fff]+")
_EVIDENCE_ID_RE = re.compile(r"\bE\d+\b")
_DIGIT_RE = re.compile(r"\d")


class CitationCheck(BaseModel):
    valid: bool
    cited: list[str] = Field(default_factory=list)
    invalid: list[str] = Field(default_factory=list)
    missing: bool = False


def _valid_refs(evidence: list[Evidence]) -> set[str]:
    refs: set[str] = set()
    for ev in evidence:
        if ev.id:
            refs.add(ev.id)
        if ev.source:
            refs.add(ev.source)
    return refs


def extract_citation_tokens(text: str) -> list[str]:
    """抽出回答里所有像引用的 token（E1 / Qxxxx / kb:xxx），去重保序。"""
    tokens: list[str] = []
    for pattern in (_EVIDENCE_ID_RE, _QUERY_ID_RE, _KB_CITATION_RE):
        for raw in pattern.findall(text or ""):
            token = raw.rstrip(".,;:)")
            if token and token not in tokens:
                tokens.append(token)
    return tokens


def verify_citations(answer: str, evidence: list[Evidence]) -> CitationCheck:
    """校验回答中的引用能否对应到 evidence。

    规则：
    1) 回答里出现的 E1 / Qxxxx / kb:xxx 必须属于 evidence 的 id 或 source；
    2) 有 evidence 且回答含阿拉伯数字时，至少引用 1 条有效证据。
    """
    text = answer or ""
    valid_refs = _valid_refs(evidence)
    tokens = extract_citation_tokens(text)
    cited = [t for t in tokens if t in valid_refs]
    invalid = [t for t in tokens if t not in valid_refs]
    missing = bool(evidence) and bool(_DIGIT_RE.search(text)) and not cited
    return CitationCheck(
        valid=not invalid and not missing,
        cited=cited,
        invalid=invalid,
        missing=missing,
    )
