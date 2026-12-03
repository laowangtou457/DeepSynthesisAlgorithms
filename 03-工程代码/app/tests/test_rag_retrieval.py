"""RAG 检索层骨架测试（PRO-005 §3.2 / §3.7）。

纪律（记忆 §9「判据必须被触发过」）：降级路径**必须有负向用例**——
只测 `pass` 的判据视为未接线。本文件对 §3.7 三项降级逐条给出触发样本：
① 索引不可用；② 加载失败/维度错配；③ 空命中。

边界：本批不落地 SW-023——测试只验证「检索层可替换 + 降级不编造来源」，
不验证任何 RAG 检索质量（embedding 为占位、P4 未定案）。
"""

from __future__ import annotations

import numpy as np
import pytest

from app.core.errors import AppError, ErrorCode
from app.inference.embedding_backend import (
    DEFAULT_DIM,
    EmbeddingBackend,
    HashEmbeddingBackend,
    available,
    get_embedder,
)
from app.repositories.retriever_repo import RetrieverDocument, RetrieverRepository
from app.services.rag_service import RagService

DOCS = [
    RetrieverDocument("D-001", "主角在雨夜确认了第一场的线索。", {"scene": 1, "style": "cold"}),
    RetrieverDocument("D-002", "分镜提示词要求镜头缓慢推近。", {"scene": 2, "style": "warm"}),
    RetrieverDocument("D-003", "第二幕的对白揭示了角色之间的误会。", {"scene": 3}),
]


# ---- embedding registry ----
def test_embedder_registry_contract() -> None:
    assert set(available()) >= {"hash", "local", "api"}
    emb = get_embedder("hash")
    assert isinstance(emb, EmbeddingBackend)
    assert emb.name == "hash"
    assert emb.is_placeholder is True  # 占位标记：不得声称质量达标


def test_embedder_unavailable_backends_fail_closed() -> None:
    # 未接入项显式抛 NOT_IMPLEMENTED，不静默降级为 hash
    for name in ("local", "api"):
        with pytest.raises(AppError) as ei:
            get_embedder(name)
        assert ei.value.code == ErrorCode.NOT_IMPLEMENTED


def test_embedder_unknown_name_rejected() -> None:
    with pytest.raises(AppError) as ei:
        get_embedder("does-not-exist")
    assert ei.value.code == ErrorCode.VALIDATION_ERROR


def test_embedder_encode_is_deterministic_and_normalized() -> None:
    e = HashEmbeddingBackend(dimension=16)
    a = e.encode(["同一句话"])
    b = e.encode(["同一句话"])
    np.testing.assert_array_equal(a, b)  # 确定性
    np.testing.assert_allclose(np.linalg.norm(a[0]), 1.0, rtol=1e-5)  # L2 归一
    assert e.encode([]).shape == (0, 16)


# ---- repository：FAISS 闭环 ----
def test_repository_build_query_roundtrip(tmp_path) -> None:
    repo = RetrieverRepository(tmp_path / "中文目录")  # 中文路径须经 ASCII 中转
    emb = HashEmbeddingBackend(dimension=DEFAULT_DIM)
    stats = repo.build(DOCS, emb)
    assert stats.count == 3
    assert stats.dimension == DEFAULT_DIM
    assert repo.is_available() is True

    hits = repo.query("第二幕的对白揭示了角色之间的误会。", emb, top_k=1)
    assert len(hits) == 1
    assert hits[0].doc_id == "D-003"
    assert hits[0].score < 1e-4  # 同一文本自命中
    assert hits[0].metadata["scene"] == 3  # 元数据保留


def test_repository_rejects_empty_and_duplicate_ids(tmp_path) -> None:
    repo = RetrieverRepository(tmp_path)
    emb = HashEmbeddingBackend()
    with pytest.raises(ValueError, match="空语料"):
        repo.build([], emb)
    with pytest.raises(ValueError, match="唯一"):
        repo.build([DOCS[0], DOCS[0]], emb)


def test_repository_dimension_mismatch_rejected(tmp_path) -> None:
    repo = RetrieverRepository(tmp_path)
    repo.build(DOCS, HashEmbeddingBackend(dimension=DEFAULT_DIM))
    # 用不同维度查询须抛错（由 rag_service 降级）
    with pytest.raises(ValueError, match="维度"):
        repo.query("任意文本", HashEmbeddingBackend(dimension=DEFAULT_DIM + 8), top_k=1)


# ---- rag_service：正向 ----
def test_rag_retrieve_happy_path(tmp_path) -> None:
    repo = RetrieverRepository(tmp_path)
    emb = HashEmbeddingBackend()
    svc = RagService(repo, emb)
    svc.build_index(DOCS)

    result = svc.retrieve("第二幕的对白揭示了角色之间的误会。", top_k=1)
    assert result.degraded is False
    # context 是给模型的正文（不含内部 doc_id）；溯源 ID 只在 sources[]（PRO-005 §4）
    assert "第二幕的对白揭示了角色之间的误会。" in result.context
    assert "D-003" not in result.context
    assert result.sources and result.sources[0]["doc_id"] == "D-003"
    # 检索产物属外部输入——须显式声明过闸义务（PRO-005 §4）
    assert result.needs_input_guard is True


# ---- rag_service：§3.7 三项降级（负向用例，逐条触发）----
def test_rag_degrade_when_index_unavailable(tmp_path) -> None:
    svc = RagService(RetrieverRepository(tmp_path / "never-built"), HashEmbeddingBackend())
    result = svc.retrieve("任意文本")
    assert result.degraded is True
    assert result.degrade_reason == "index_unavailable"
    assert result.context == ""
    assert result.sources == []  # 不编造来源


def test_rag_degrade_on_dimension_mismatch(tmp_path) -> None:
    repo = RetrieverRepository(tmp_path)
    repo.build(DOCS, HashEmbeddingBackend(dimension=DEFAULT_DIM))
    # 查询用不同维度的 embedder ⇒ 触发 index_load_failed 降级
    svc = RagService(repo, HashEmbeddingBackend(dimension=DEFAULT_DIM + 8))
    result = svc.retrieve("任意文本")
    assert result.degraded is True
    assert result.degrade_reason == "index_load_failed"
    assert result.context == "" and result.sources == []


def test_rag_degrade_on_corrupt_index(tmp_path) -> None:
    """QA B1：索引损坏（faiss.read_index 抛 RuntimeError）须走降级，不穿透。

    「加载失败」半分支的真实负向样本——此前仅有维度错配用例，属判据空跑。
    """
    repo = RetrieverRepository(tmp_path)
    repo.build(DOCS, HashEmbeddingBackend())
    # 破坏 index.faiss（三件套仍在 ⇒ is_available=True），伪造损坏索引
    (tmp_path / "index.faiss").write_bytes(b"NOT_A_VALID_FAISS_INDEX")
    svc = RagService(repo, HashEmbeddingBackend())
    result = svc.retrieve("任意文本")
    assert result.degraded is True
    assert result.degrade_reason == "index_load_failed"
    assert result.context == "" and result.sources == []
    assert result.notes and "RuntimeError" in result.notes[0]  # 异常类型如实留痕


def test_rag_degrade_on_missing_meta_key(tmp_path) -> None:
    """QA B1：meta.json 缺 dimension 键（KeyError）须走降级，不穿透。"""
    repo = RetrieverRepository(tmp_path)
    repo.build(DOCS, HashEmbeddingBackend())
    (tmp_path / "meta.json").write_text("{}", encoding="utf-8")
    svc = RagService(repo, HashEmbeddingBackend())
    result = svc.retrieve("任意文本")
    assert result.degraded is True
    assert result.degrade_reason == "index_load_failed"
    assert result.context == "" and result.sources == []


def test_rag_degrade_on_empty_hit(tmp_path, monkeypatch) -> None:
    repo = RetrieverRepository(tmp_path)
    repo.build(DOCS, HashEmbeddingBackend())
    # 强制 repository.query 返回空命中 ⇒ 触发 empty_hit 降级（不编造来源）
    monkeypatch.setattr(repo, "query", lambda *a, **k: [])
    svc = RagService(repo, HashEmbeddingBackend())
    result = svc.retrieve("任意文本")
    assert result.degraded is True
    assert result.degrade_reason == "empty_hit"
    assert result.context == "" and result.sources == []


def test_rag_placeholder_never_claims_quality(tmp_path) -> None:
    """占位 embedding 的建库统计须如实标记 is_placeholder=True。"""
    svc = RagService(RetrieverRepository(tmp_path), HashEmbeddingBackend())
    stats = svc.build_index(DOCS)
    assert stats.is_placeholder is True
    assert stats.embedding_name == "hash"


def test_rag_top_k_default_comes_from_settings(tmp_path, monkeypatch) -> None:
    """QA S2：top_k 缺省值单一真值源来自 Settings，不在签名内联 3。"""
    from app.core.config import get_settings

    monkeypatch.setenv("APP_RAG_TOP_K", "2")
    get_settings.cache_clear()
    try:
        repo = RetrieverRepository(tmp_path)
        repo.build(DOCS, HashEmbeddingBackend())
        svc = RagService(repo, HashEmbeddingBackend())
        result = svc.retrieve("第二幕的对白揭示了角色之间的误会。")  # 不传 top_k
        assert len(result.hits) == 2  # 来自配置 APP_RAG_TOP_K=2
    finally:
        get_settings.cache_clear()


def test_ascii_stage_names_unique(tmp_path) -> None:
    """QA S1：并发中转文件名唯一，避免读到半写文件。"""
    p1 = RetrieverRepository._ascii_stage("index.faiss")
    p2 = RetrieverRepository._ascii_stage("index.faiss")
    assert p1 != p2
