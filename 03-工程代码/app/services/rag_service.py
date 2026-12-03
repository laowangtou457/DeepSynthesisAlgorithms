"""检索编排骨架 + 降级路径（PRO-005 §3.2 / §3.7 / §4）。

职责：
- 把一次 query 交给 `RetrieverRepository` 检索；
- 组装 `retrieved_context` 与 `sources[]` 候选（语料 ID + 定位）；
- **降级**：索引不可用／加载失败／空命中一律「无检索生成」，且**不编造来源**。

边界（严格遵守 PRO-005 立场声明与 R3 硬约束）：
- ⚠️ **本服务不注入生成调用**。R3 的注入点须落在 `SW-009/010` 输入侧双闸的
  下游内侧（先过闸、再注入），且候选评审 `ISSUE-022`（`sources[]` 承载形态）
  待定案——两者都属 `T-007`（P2、前置未清），本批**不碰**。
- 检索命中内容是**外部输入**：本服务产出的是候选 context，调用方在 R3 接线时
  必须把它送进输入侧双闸（`SW-009/010`），不得绕过。本批以 `needs_input_guard`
  字段显式声明这一义务（代码级证据留待 R3 实现）。
- 不改任何交付契约／模板／判据；不登记 `T-007` 状态变更。

因此本服务当前**不被任何端点调用**，仅作为可测试的编排骨架存在；
一旦 R2/R3 前置（P2 语料、P4 embedding、ISSUE-022）定案，在此接线即可，
检索层与生成层保持单向依赖（LoRA 扩展接口预留）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.inference.embedding_backend import EmbeddingBackend
from app.repositories.retriever_repo import RetrievalHit, RetrieverDocument, RetrieverRepository


@dataclass(frozen=True)
class RetrievalResult:
    """一次检索的产物——供上层判断降级与组装 context。"""

    query: str
    context: str
    sources: list[dict[str, str]] = field(default_factory=list)
    hits: list[RetrievalHit] = field(default_factory=list)
    #: 是否走了降级路径（索引不可用／失败／空命中）
    degraded: bool = False
    #: 降级原因（机器码，便于 meta.notes 登记；不编造来源）
    degrade_reason: str = ""
    #: 检索产物属外部输入——R3 接线时必须先过输入侧双闸（PRO-005 §4）
    needs_input_guard: bool = False
    notes: list[str] = field(default_factory=list)


class RagService:
    """检索编排（R2 骨架）——由外部注入 repository 与 embedder，便于测试替身。"""

    def __init__(self, repository: RetrieverRepository, embedder: EmbeddingBackend) -> None:
        self._repo = repository
        self._embedder = embedder

    def build_index(self, documents: list[RetrieverDocument]):
        """委托 repository 建库；不在此处声称任何检索质量。"""
        return self._repo.build(documents, self._embedder)

    def retrieve(self, query: str, *, top_k: int | None = None) -> RetrievalResult:
        """检索并组装结果；任何失败都降级为无检索，绝不编造来源。

        `top_k=None` 时读配置 `APP_RAG_TOP_K`（**单一真值源**，不在签名里内联默认值）。
        """
        if top_k is None:
            from app.core.config import get_settings

            top_k = get_settings().rag_top_k

        # §3.7 降级①：索引不可用（未建／加载失败）
        if not self._repo.is_available():
            return RetrievalResult(
                query=query,
                context="",
                degraded=True,
                degrade_reason="index_unavailable",
                notes=["检索索引不可用，已降级为无检索生成（PRO-005 §3.7）"],
            )

        try:
            hits = self._repo.query(query, self._embedder, top_k=top_k)
        except Exception as exc:  # noqa: BLE001 —— §3.7 降级②：检索是增强项，任何失败都不拖垮生成
            # 覆盖：索引损坏 RuntimeError／文件占用 OSError／meta 缺键 KeyError／
            # 维度错配 ValueError／FAISS 未装 ImportError 等一切可预见失败。
            # 异常类型如实写进 notes 留痕（不静默吞错）；绝不编造来源。
            return RetrievalResult(
                query=query,
                context="",
                degraded=True,
                degrade_reason="index_load_failed",
                notes=[f"检索失败已降级为无检索生成：{type(exc).__name__}（PRO-005 §3.7）"],
            )

        # §3.7 降级③：空命中——按无检索走，不编造来源
        if not hits:
            return RetrievalResult(
                query=query,
                context="",
                degraded=True,
                degrade_reason="empty_hit",
                notes=["检索命中为空，已降级为无检索生成，不编造来源（PRO-005 §3.7）"],
            )

        # 正常命中：组装 context 与 sources（候选形态，ISSUE-022 未定案）
        context = "\n\n".join(
            f"[{i + 1}] {h.text}" for i, h in enumerate(hits)
        )
        sources = [
            {"doc_id": h.doc_id, "locator": f"hit:{i + 1}", "score": str(h.score)}
            for i, h in enumerate(hits)
        ]
        return RetrievalResult(
            query=query,
            context=context,
            sources=sources,
            hits=hits,
            degraded=False,
            degrade_reason="",
            # 检索产物属外部输入——R3 接线时须先过 SW-009/010 输入侧双闸
            needs_input_guard=True,
            notes=["检索命中为外部输入候选，注入生成前须过输入侧双闸（PRO-005 §4）"],
        )

    @staticmethod
    def default_index_dir() -> Path:
        """默认索引落点——工程内 `.wb-e2e/rag/`（gitignore，符合 REQ-001 §10.1）。"""
        from app.core.logging import _PROJECT_ROOT

        return _PROJECT_ROOT / ".wb-e2e" / "rag"
