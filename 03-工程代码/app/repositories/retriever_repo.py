"""向量库读写层（PRO-005 §3.2——**唯一接触向量库的地方**）。

职责：
- 把 `RetrieverDocument[]` 编码后写入 FAISS 索引并落盘；
- 加载索引并按 query 向量检索，返回带分数的 `RetrievalHit[]`；
- **自管 ID 映射与元数据**（PRO-005 §3.5：FAISS 无内置元数据过滤，
  语料 ID、场次/风格锚点须由本层维护）。

边界（严格遵守）：
- 本层**不编码文本**——`encode` 由 `inference.embedding_backend` 承担并注入；
- 本层**不组装上下文、不注入生成**——那是 `services/rag_service.py`（R3）的事；
- 索引与语料落 **E/F 盘**（`REQ-001` §10.1「C 盘只放运行环境」），默认落工程
  内 `.wb-e2e/rag/`（gitignore），部署时由配置指定大盘路径。

⚠️ Windows 中文路径坑：FAISS 的 C++ 文件 IO 按 ANSI 解析，打不开含中文的
路径（如 `E:\\深度合成算法工程材料\\...`）⇒ 一律经 `%TEMP%` 纯 ASCII 路径
中转读写，再由 Python `shutil` 搬到最终目录（`DEV-20261203-001` 实证）。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from app.inference.embedding_backend import EmbeddingBackend

#: 索引产物文件名（与 docs.json 配套）
INDEX_FILENAME = "index.faiss"
DOCS_FILENAME = "docs.json"
META_FILENAME = "meta.json"


@dataclass(frozen=True)
class RetrieverDocument:
    """入库语料单元——ID 与元数据由本层自管，FAISS 只存向量。"""

    doc_id: str
    text: str
    #: 保留场次/风格锚点等元数据（PRO-005 §3.2「元数据保留」）；不参与向量化
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetrievalHit:
    """单条检索命中——分数为 L2 距离（越小越近），附原文与元数据。"""

    doc_id: str
    text: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BuildStats:
    """建库统计——供举证「建了多少、维度多少」，不承诺检索质量。"""

    count: int
    dimension: int
    index_path: str
    embedding_name: str
    is_placeholder: bool


class RetrieverRepository:
    """FAISS 索引的构建、持久化与查询（无状态；当前进程内单实例可复用）。"""

    def __init__(self, index_dir: str | Path) -> None:
        self.index_dir = Path(index_dir)

    # ---- 路径与落盘 ----
    def _paths(self) -> tuple[Path, Path, Path]:
        return (
            self.index_dir / INDEX_FILENAME,
            self.index_dir / DOCS_FILENAME,
            self.index_dir / META_FILENAME,
        )

    @staticmethod
    def _ascii_stage(filename: str) -> Path:
        """FAISS C++ IO 用纯 ASCII 中转路径；最终文件由 shutil 搬到中文目录。

        文件名掺 PID + uuid——并发 build/query 不共用同一中转文件（QA S1），
        避免读到半写文件；调用方负责在 `finally` 中 `unlink`。
        """
        base = Path(tempfile.gettempdir()) / "rag_retriever_stage"
        base.mkdir(parents=True, exist_ok=True)
        return base / f"{uuid.getnode()}_{uuid.uuid4().hex[:12]}_{filename}"

    def is_available(self) -> bool:
        """索引是否就绪（存在 index + docs + meta 三件套）。"""
        index_path, docs_path, meta_path = self._paths()
        return index_path.exists() and docs_path.exists() and meta_path.exists()

    # ---- 建库 ----
    def build(self, documents: list[RetrieverDocument], embedder: EmbeddingBackend) -> BuildStats:
        """编码并构建 L2 索引，落盘三件套。空语料不建库（显式报错，不生成空索引）。"""
        import faiss  # 延迟导入：未装 FAISS 时本模块仍可被 import（降级判断用）

        if not documents:
            raise ValueError("拒绝用空语料建索引——空库应走降级路径（PRO-005 §3.7）")
        ids = [d.doc_id for d in documents]
        if len(ids) != len(set(ids)):
            raise ValueError("doc_id 必须唯一——ID 映射不可重复")

        matrix = embedder.encode([d.text for d in documents])
        dim = embedder.dimension
        if matrix.shape != (len(documents), dim):
            raise ValueError(
                f"embedding 输出维度错配：期望 {(len(documents), dim)}，实得 {matrix.shape}"
            )

        index = faiss.IndexFlatL2(dim)
        index.add(np.ascontiguousarray(matrix, dtype="float32"))

        self.index_dir.mkdir(parents=True, exist_ok=True)
        index_path, docs_path, meta_path = self._paths()
        staged = self._ascii_stage(INDEX_FILENAME)
        try:
            faiss.write_index(index, str(staged))
            shutil.copyfile(staged, index_path)
        finally:
            staged.unlink(missing_ok=True)  # 并发安全：中转件用后即删

        # docs.json：ID → 原文/元数据的自管映射（向量索引里只存顺序，位置即下标）
        docs_path.write_text(
            json.dumps(
                [
                    {"doc_id": d.doc_id, "text": d.text, "metadata": d.metadata}
                    for d in documents
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        meta_path.write_text(
            json.dumps(
                {
                    "dimension": dim,
                    "count": len(documents),
                    "embedding_name": embedder.name,
                    "is_placeholder": embedder.is_placeholder,
                    "metric": "L2",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return BuildStats(
            count=len(documents),
            dimension=dim,
            index_path=str(index_path),
            embedding_name=embedder.name,
            is_placeholder=embedder.is_placeholder,
        )

    # ---- 查询 ----
    def query(
        self, text: str, embedder: EmbeddingBackend, *, top_k: int = 3
    ) -> list[RetrievalHit]:
        """检索；索引不可用或维度错配时抛异常，由上层 rag_service 决定降级。"""
        import faiss  # 延迟导入

        if not self.is_available():
            raise FileNotFoundError("向量索引三件套不齐全——应由上层降级为无检索生成")
        index_path, docs_path, meta_path = self._paths()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if embedder.dimension != meta["dimension"]:
            raise ValueError(
                f"查询向量维度 {embedder.dimension} 与索引维度 {meta['dimension']} 不符"
            )

        staged = self._ascii_stage(INDEX_FILENAME)
        try:
            shutil.copyfile(index_path, staged)
            index = faiss.read_index(str(staged))
        finally:
            staged.unlink(missing_ok=True)  # 并发安全：中转件用后即删
        docs = json.loads(docs_path.read_text(encoding="utf-8"))

        k = max(1, min(top_k, index.ntotal))
        vec = embedder.encode_one(text).reshape(1, -1)
        distances, indices = index.search(np.ascontiguousarray(vec, dtype="float32"), k)
        hits: list[RetrievalHit] = []
        for position, distance in zip(indices[0], distances[0]):
            pos = int(position)
            if pos < 0 or pos >= len(docs):  # FAISS 空位哨兵 -1
                continue
            row = docs[pos]
            hits.append(
                RetrievalHit(
                    doc_id=row["doc_id"],
                    text=row["text"],
                    score=round(float(distance), 6),
                    metadata=row.get("metadata", {}),
                )
            )
        return hits
