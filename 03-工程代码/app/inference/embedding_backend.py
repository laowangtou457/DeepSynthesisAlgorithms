"""Embedding 推理后端契约与可替换 registry（PRO-005 §3.2 / §3.4）。

架构约定：
- 与文本生成后端 `app/inference/base.py` + `registry.py` **同构**——检索层只依赖
  本契约，具体 embedding 模型经 `get_embedder()` 解析，切换只改配置
  `APP_RAG_EMBEDDING_BACKEND`，业务代码零改动（LoRA 扩展接口预留的落点）。
- `Retriever` 的 `encode` 由本层承担；本层**不接触向量库**（那是
  `repositories/retriever_repo.py` 的唯一职责）。

⚠️ **P4 embedding 选型未定案**（PRO-005 §5：未选型／未下载／许可未核）。
本批只提供：① `EmbeddingBackend` 契约；② `hash` 占位实现（确定性字符
bigram 哈希，仅为跑通链路，**不得**据此声称 embedding 已选型或 RAG 检索
质量达标）；③ `local` / `api` 保留注册位并显式抛 `NOT_IMPLEMENTED`
——宁可显式报「未接入」，也不静默降级。

真正的 embedding 模型须在 P4 定案＋许可核验＋权重落盘后，以新 factory 注册，
不改动本契约与检索层。
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path

import numpy as np

from app.core.errors import AppError, ErrorCode

#: 占位哈希向量的维度（与 faiss_smoke demo 一致；真实维度由 embedding 模型定）
DEFAULT_DIM = 32


class EmbeddingBackend(ABC):
    """Embedding 后端统一契约——把文本编码成 L2 归一化向量。"""

    name: str = "base"
    dimension: int = DEFAULT_DIM
    #: 占位实现的标记；真实模型须置 False（供上层判断是否可对外声称检索质量）
    is_placeholder: bool = True

    @abstractmethod
    def encode(self, texts: list[str]) -> np.ndarray:
        """批量编码；返回 shape `(N, dimension)` 的 float32 矩阵，逐行 L2 归一化。"""

    def encode_one(self, text: str) -> np.ndarray:
        """单条编码（检索 query 用）；返回 shape `(dimension,)` 的 float32 向量。"""
        return self.encode([text])[0]


class HashEmbeddingBackend(EmbeddingBackend):
    """确定性字符 bigram 哈希占位实现——**非真实 embedding，P4 未定案**。

    仅用于：跑通 RAG 链路、自动化测试、举证「检索层可替换」。
    语义质量不代表任何真实 embedding 模型，禁止用于对外质量声明。
    """

    name = "hash"
    is_placeholder = True

    def __init__(self, dimension: int = DEFAULT_DIM) -> None:
        self.dimension = dimension

    def encode(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimension), dtype="float32")
        matrix = np.vstack([self._encode_one(t) for t in texts]).astype("float32")
        return matrix

    def _encode_one(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dimension, dtype="float32")
        grams = [text[i : i + 2] for i in range(len(text) - 1)] or [text]
        for gram in grams:
            digest = hashlib.sha256(gram.encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:4], "little") % self.dimension
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[bucket] += sign
        norm = float(np.linalg.norm(vec))
        if norm:
            vec /= norm
        return vec


class Qwen3EmbeddingBackend(EmbeddingBackend):
    """Qwen3-Embedding 真实模型后端（**P4 选型定案**，2026-12-03 项目方拍板）。

    - 权重：`E:\\models\\Qwen3-Embedding-0.6B`（Apache 2.0，ModelScope 下载，
      官方核验留痕 `DEV-20261203-003`；CM-001 §11.3 第 5 行登记）。
    - 编码：causal LM **last-token pooling** ＋ L2 归一化（官方推荐用法）；
      默认输出 1024 维（模型支持 MRL 自定义 32~1024，本骨架先用原生维度）。
    - 设备：默认 **CPU**（`PRO-005` §3.6 路线 2——显存让给生成模型）；
      `torch` / `transformers` 属可选依赖（`pip install .[rag]`），**延迟加载**，
      未安装或权重缺失时在首次 `encode` 才报错（import 本模块不受影响）。
    """

    name = "qwen3"
    is_placeholder = False
    #: 官方模型卡的检索指令前缀（instruction-aware；骨架期默认关闭）
    QUERY_INSTRUCTION = ""

    def __init__(
        self,
        model_dir: str | None = None,
        *,
        dimension: int = 1024,
        device: str = "cpu",
        max_length: int = 2048,
        batch_size: int = 16,
    ) -> None:
        self.dimension = dimension
        self._model_dir = model_dir
        self._device = device
        self._max_length = max_length
        self._batch_size = batch_size
        self._model = None
        self._tokenizer = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        if self._model_dir is None:
            from app.core.config import get_settings

            self._model_dir = get_settings().rag_embedding_model_dir
        if not self._model_dir:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                "Qwen3-Embedding 权重目录未配置（APP_RAG_EMBEDDING_MODEL_DIR）",
            )
        try:
            import torch
            from transformers import AutoModel, AutoTokenizer
        except ImportError as exc:  # 可选依赖未装——如实报，不静默降级
            raise AppError(
                ErrorCode.NOT_IMPLEMENTED,
                "RAG 依赖未安装（torch/transformers 属可选组）：pip install .[rag]",
            ) from exc

        if not Path(self._model_dir).exists():
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                f"embedding 权重目录不存在：{self._model_dir}",
            )
        self._tokenizer = AutoTokenizer.from_pretrained(
            self._model_dir, padding_side="left", trust_remote_code=False
        )
        self._model = (
            AutoModel.from_pretrained(self._model_dir, trust_remote_code=False)
            .to(self._device)
            .eval()
        )
        self._torch = torch

    @staticmethod
    def _last_token_pool(last_hidden_state, attention_mask):
        """官方 last-token pooling：兼容左右两种 padding（按 mask 找每行末个有效位）。"""
        import torch

        mask = attention_mask.unsqueeze(-1)
        seq_len = mask.sum(dim=1)
        idx = (seq_len - 1).view(-1, 1, 1).expand(-1, 1, last_hidden_state.size(-1))
        return torch.gather(last_hidden_state, 1, idx).squeeze(1)

    def encode(self, texts: list[str]) -> np.ndarray:
        self._ensure_loaded()
        torch = self._torch
        if not texts:
            return np.zeros((0, self.dimension), dtype="float32")
        outputs: list[np.ndarray] = []
        with torch.no_grad():
            for start in range(0, len(texts), self._batch_size):
                batch = texts[start : start + self._batch_size]
                encoded = self._tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self._max_length,
                    return_tensors="pt",
                ).to(self._device)
                hidden = self._model(**encoded).last_hidden_state
                pooled = self._last_token_pool(hidden, encoded["attention_mask"])
                pooled = torch.nn.functional.normalize(pooled, p=2, dim=1)
                # 权重可能为 BFloat16（CPU numpy 不支持）——先转 float32 再落 numpy
                outputs.append(pooled.float().cpu().numpy().astype("float32"))
        return np.vstack(outputs)


_FACTORIES: dict[str, Callable[[], EmbeddingBackend]] = {}


def register(name: str, factory: Callable[[], EmbeddingBackend]) -> None:
    _FACTORIES[name] = factory


def _unavailable(name: str) -> Callable[[], EmbeddingBackend]:
    def factory() -> EmbeddingBackend:  # pragma: no cover - 仅在误配时触发
        raise AppError(
            ErrorCode.NOT_IMPLEMENTED,
            f"Embedding 后端「{name}」尚未接入（P4 选型定案后注册见 PRO-005 §5）",
            details={"available": available()},
        )

    return factory


def _qwen3_factory() -> EmbeddingBackend:
    """运行时读配置装配（不加载权重；首次 encode 才触发）。"""
    from app.core.config import get_settings

    s = get_settings()
    return Qwen3EmbeddingBackend(
        model_dir=s.rag_embedding_model_dir or None,
        device=s.rag_embedding_device,
    )


register("hash", HashEmbeddingBackend)
register("qwen3", _qwen3_factory)
register("local", _unavailable("local"))
register("api", _unavailable("api"))


def available() -> list[str]:
    return sorted(_FACTORIES)


def get_embedder(name: str | None = None, *, dimension: int = DEFAULT_DIM) -> EmbeddingBackend:
    """按名取实例；缺省读配置 `APP_RAG_EMBEDDING_BACKEND`。

    占位实现按传入 dimension 构造（与索引维度一致，避免落库/查询维度错配）。
    """
    if name is None:
        from app.core.config import get_settings

        name = get_settings().rag_embedding_backend
    factory = _FACTORIES.get(name)
    if factory is None:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            f"未知的 Embedding 后端「{name}」",
            details={"available": available()},
        )
    # hash 工厂带 dimension 参数；其余工厂（含占位 unavailable）无参
    if name == "hash":
        return HashEmbeddingBackend(dimension=dimension)
    return factory()
