#!/usr/bin/env python
"""FAISS 依赖验证 demo —— 最小「向量索引 + 检索」闭环（**不是** SW-023 RAG 落地）。

## 先说清楚定位（避免越界声明）

- 本脚本只验证 `faiss-cpu` 这个依赖**装好了、能用**：建索引 → 落盘 → 重载 → 检索 → 命中。
- 依 `PRO-005` §2 口径：**离线检索脚本 ≠ SW-023 检索增强**。真正的 RAG 要等 P1~P6 前置
  就绪、R2 开工，正式模块落点是 `repositories/retriever_repo.py` / `services/rag_service.py`
   / `inference/embedding_backend.py`（§3.2）。本脚本**不占这些产物位、不动任何契约与模板**。
- 向量化用**确定性字符哈希**（免下载模型）。这**不是** `PRO-005` §3.4 的 embedding 选型
  （P4 前置仍未定案）——只是给 FAISS 喂一组可复现的向量，好让索引/检索链路能跑起来。
- 索引与文档落 `.wb-e2e/faiss_smoke/`（gitignore，随工程在 E 盘）——遵守
  `REQ-001` §10.1「C 盘只放运行环境、向量索引与语料落 E/F 盘」的路径约定。

## 怎么用

```bash
cd 03-工程代码
python app/tools/faiss_smoke.py            # 建索引 + 检索，打人读结论
python app/tools/faiss_smoke.py --json     # 机读（贴进报告/CI）
python app/tools/faiss_smoke.py --rebuild # 强制重建索引
```

退出码：0 = 闭环验证通过；1 = 失败（依赖缺失 / 命中不符 / 落盘重载不一致）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

import numpy as np

# 允许 `python app/tools/faiss_smoke.py` 直接跑（工程根 = app 的上一级）
_APP_DIR = Path(__file__).resolve().parents[1]
_CODE_DIR = _APP_DIR.parent
if str(_CODE_DIR) not in sys.path:
    sys.path.insert(0, str(_CODE_DIR))

try:
    import faiss
except ImportError as exc:  # 依赖没装就明确报，不吞
    print(f"FAIL: faiss 未安装（{exc}）——请 pip install faiss-cpu", file=sys.stderr)
    raise SystemExit(1)

#: 演示向量维度（真实 R2 由 embedding 模型决定，这里只为跑通链路）
DIM = 32

#: 中性示例语料（不含真实企业名/人名/受控内容）
DOCS = [
    "主角在雨夜确认了剧本第一场的线索。",
    "分镜提示词要求镜头缓慢推近，光线偏冷。",
    "第二幕的对白揭示了角色之间的误会。",
    "旁白交代了故事发生在旧城区的茶馆。",
    "结尾的反转来自一封未被拆开的信。",
    "角色决定离开城市，去寻找失散的亲人。",
]

#: 索引产物目录（gitignore）
OUT_DIR = _CODE_DIR / ".wb-e2e" / "faiss_smoke"
INDEX_FILE = OUT_DIR / "index.faiss"
DOCS_FILE = OUT_DIR / "docs.json"


def embed(text: str, dim: int = DIM) -> np.ndarray:
    """确定性字符 bigram 哈希向量（L2 归一化）。

    仅用于验证 FAISS；与 `PRO-005` §3.4 的 embedding 选型无关。
    """
    vec = np.zeros(dim, dtype="float32")
    grams = [text[i : i + 2] for i in range(len(text) - 1)] or [text]
    for gram in grams:
        h = hashlib.sha256(gram.encode("utf-8")).digest()
        bucket = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if h[4] & 1 else -1.0
        vec[bucket] += sign
    norm = float(np.linalg.norm(vec))
    if norm:
        vec /= norm
    return vec


def build_index(docs: list[str]) -> faiss.Index:
    """构建 L2 索引并把向量加入（FAISS 无内置元数据，ID 映射由 docs.json 自管）。"""
    index = faiss.IndexFlatL2(DIM)
    matrix = np.vstack([embed(d) for d in docs]).astype("float32")
    index.add(matrix)
    return index


def _ascii_stage() -> Path:
    """FAISS 的 C++ 文件 IO 在 Windows 上打不开含中文的路径（按 ANSI 解析）。
    用一个纯 ASCII 的临时目录做中转；最终产物仍由 shutil 搬到 E 盘 OUT_DIR。"""
    base = Path(tempfile.gettempdir()) / "faiss_smoke_stage"
    base.mkdir(parents=True, exist_ok=True)
    return base / "index.faiss"


def persist(index: faiss.Index, docs: list[str]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    staged = _ascii_stage()
    faiss.write_index(index, str(staged))  # 纯 ASCII 路径，C++ 层可写
    shutil.copyfile(staged, INDEX_FILE)     # 搬到最终落点（中文路径由 Python 处理）
    DOCS_FILE.write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")


def reload() -> tuple[faiss.Index, list[str]]:
    staged = _ascii_stage()
    shutil.copyfile(INDEX_FILE, staged)     # 先搬回 ASCII 路径
    index = faiss.read_index(str(staged))
    docs = json.loads(DOCS_FILE.read_text(encoding="utf-8"))
    return index, docs


def query(index: faiss.Index, docs: list[str], text: str, top_k: int = 2) -> list[dict]:
    distances, ids = index.search(embed(text).reshape(1, -1), top_k)
    return [
        {"rank": r + 1, "id": int(i), "distance": round(float(d), 6), "doc": docs[int(i)]}
        for r, (i, d) in enumerate(zip(ids[0], distances[0]))
        if int(i) >= 0
    ]


def main() -> int:
    ap = argparse.ArgumentParser(description="FAISS 依赖验证 demo")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--rebuild", action="store_true", help="强制重建索引")
    args = ap.parse_args()

    report: dict = {
        "faiss_version": faiss.__version__,
        "numpy_version": np.__version__,
        "dim": DIM,
        "doc_count": len(DOCS),
        "index_file": str(INDEX_FILE),
    }

    try:
        if args.rebuild or not (INDEX_FILE.exists() and DOCS_FILE.exists()):
            index = build_index(DOCS)
            persist(index, DOCS)
            report["index_action"] = "built"
        else:
            index, loaded_docs = reload()
            if loaded_docs != DOCS:
                raise AssertionError("重载后的文档与源文档不一致")
            report["index_action"] = "reloaded"

        # 用第 3 条原文检索，top-1 应命中自己（距离≈0）——闭环判据
        probe = DOCS[2]
        hits = query(index, DOCS, probe, top_k=2)
        report["probe"] = probe
        report["hits"] = hits

        ok = bool(hits) and hits[0]["id"] == 2 and hits[0]["distance"] < 1e-4
        report["result"] = "PASS" if ok else "FAIL"
        if not ok:
            report["reason"] = "top-1 未命中探针文档或距离不为 0"
    except Exception as exc:  # noqa: BLE001 —— 验证脚本要如实报任何失败
        report["result"] = "FAIL"
        report["reason"] = f"{type(exc).__name__}: {exc}"

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"FAISS {report['faiss_version']} / numpy {report['numpy_version']} / dim={DIM}")
        print(f"索引：{report.get('index_action', 'n/a')} @ {INDEX_FILE}")
        print(f"探针：{report.get('probe', '')}")
        for h in report.get("hits", []):
            print(f"  top{h['rank']} [{h['distance']}] {h['doc']}")
        print(f"判定：{report['result']}" + (f"  ({report['reason']})" if "reason" in report else ""))

    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
