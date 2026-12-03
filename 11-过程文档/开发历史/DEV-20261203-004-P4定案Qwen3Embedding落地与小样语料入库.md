# 开发历史 · P4 定案 Qwen3-Embedding 落地与小样语料入库

| 项目 | 内容 |
| --- | --- |
| 记录编号 | DEV-20261203-004 |
| 记录时间 | 2026-12-03 |
| 动作类型 | 选型落地 / 外部来源登记 / 语料入库 / 真模型实测 |
| 触发来源 | 项目方 2026-12-03 拍板：「① embedding 使用 Qwen3-0.6B；② 语料暂时无法提供，你能帮我补充吗」——两项均在本批落地 |
| 涉及目录 | `03-工程代码/app/inference/embedding_backend.py`、`app/core/config.py`、`app/.env.example`、`app/pyproject.toml`、`app/tests/test_rag_retrieval.py`、`13-项目配置管理/CM-001`（V1.18）、`05-数据管理/DATA-001`（V1.1）、`05-数据管理/rag_corpus/`（新建）、两清单 |
| 状态 | 已完成（P4 定案落地＋小样打通；检索质量迭代属 R2/R3） |

---

## 1 动作摘要

依项目方两项拍板：**① P4 embedding 选型定案为 `Qwen3-Embedding-0.6B`**（承 `DEV-20261203-003` 官方核验），完成权重下载、CM-001 §11.3 B 类登记、真实后端注册与端到端实测；**② 语料由工程侧补充**——按 DATA-001 口径如实登记为 `SYNTH`「AI 辅助构造」（**不冒充自有业务数据**），30 条小样入库并建真实索引检索实测。`SW-023` 仍非落地（R3 注入未接线）；`T-007` 状态不变。

## 2 变更明细

| 变更对象 | 变更 | 说明 |
| --- | --- | --- |
| `E:\models\Qwen3-Embedding-0.6B` | **权重落盘**（工程外不入版本控制） | ModelScope 唯一来源，1.12 GB / 13 文件，下载 28 s（42 MB/s）；`download_qwen3_embedding.py` 承 `download_qwen.py` 模式（断点续传） |
| `CM-001` §11.3 | **新增第 5 行**外部来源＋V1.17→**V1.18** | Apache 2.0（2026-12-03 官方核验）；版本锁定＝ModelScope 主干快照（下载日），`revision` 登记位随 §11.2 回填 |
| `embedding_backend.py` | 新增 `Qwen3EmbeddingBackend`（`is_placeholder=False`） | last-token pooling（官方实现，兼容左右 padding）＋L2 归一；**延迟加载**（首次 encode 才加载权重）；**BF16→float32 转换**（CPU numpy 不支持 bf16，首跑实测暴露即修）；权重缺失显式报错不回落 hash；`torch`/`transformers` 走 `[rag]` 可选组 |
| `config.py`＋`.env.example` | `APP_RAG_EMBEDDING_MODEL_DIR`（默认 `E:\models\Qwen3-Embedding-0.6B`）、`APP_RAG_EMBEDDING_DEVICE`（默认 cpu＝`PRO-005` §3.6 路线 2） | hash 仍是默认后端；切 qwen3 只改 `APP_RAG_EMBEDDING_BACKEND=qwen3` |
| `pyproject.toml` | 新增 `[rag]` 可选依赖组 | `torch>=2.0`、`transformers>=4.51`（实测装 torch 2.15.0+cpu／transformers 5.25.0，走阿里云镜像）——重依赖不进主组，主服务安装不受影响 |
| `DATA-001` | V1.0→**V1.1**：§3 新增 **`SRC-005`**（`SYNTH`） | 30 条检索参考知识，本体落 `rag_corpus/SRC-005_检索参考小样语料.jsonl`；⚠️ **来源如实登记「AI 辅助构造，非自有业务数据」**，`SRC-001` 缺口依然存在；§5 缺口 2 行同步更新；无受控词面、无个人信息、无第三方内容 |
| 测试 | `test_rag_retrieval.py` 16→**19** 项 | qwen3 工厂注册/真实声明/1024 维/空列表不加载；权重缺失 fail-closed；`get_embedder` 分发不加载。真模型端到端走独立脚本（不入 pytest，避免 1.2 GB 加载拖垮全量） |

## 3 验证与复核（真模型端到端实测）

- 加载：`E:\models\Qwen3-Embedding-0.6B`，CPU，9.4 s。
- 编码：SRC-005 全 30 条 → **(30, 1024)**，**~397 ms/条**（CPU）；L2 归一 norm ∈ [0.9977, 1.0028]；**确定性一致**（同文本两次编码 allclose 通过）。
- 建库：经 `RetrieverRepository` 建 IndexFlatL2 dim=1024，`is_placeholder=False`，三件套落 `.wb-e2e/rag_qwen3_test/`（gitignore）。
- **语义命中实测（如实记录，不修饰）**：4 条语义查询命中 2/4（查询非原文）——「镜头时长节奏」✓「对白太长」✓；「AI 标记」✗「伏笔安排」✗。指令前缀（instruction-aware 官方推荐格式）实验**无改善**（仍 2/4）。**结论：0.6B 在创作方法论语料上语义召回一般**；改进路径（rerank／更大尺寸 4B~8B／语料 QA 化改写）属 R2/R3 迭代，本骨架期数字**不进任何对外质量声明**。
- 全量 pytest：**732 passed**（基线 729＋3），零回归。
- md2xlsx 重跑：123 份转换 / 0 失败（CM-001.xlsx 派生视图已同步）。

## 4 遗留与边界

1. `DATA-001.xlsx`（05-数据管理派生视图）未刷新——05-数据管理**不在 md2xlsx 覆盖范围**（历史口径），派生视图与主件 V1.1 存在漂移；不擅自扩工具范围，留待项目方裁定是否纳入。
2. 语义召回 2/4 为实测基线；**不得据此声称 RAG 检索质量达标**（0.6B 效率优先，质量迭代属 R2/R3）。
3. `SW-023` 仍非落地：R3 注入未接线（须过输入侧双闸＋`ISSUE-022` 定案）；`SRC-001`（自有业务语料）缺口不变。
4. torch 2.15.0+cpu / transformers 5.25.0 装入 venv——属 `[rag]` 可选组范围的环境变更，如实登记；未影响既有依赖（numpy 2.5.4 未动）。
5. `revision` 登记位（CM-001 §11.3 第 5 行）随 §11.2 实测回填（ModelScope 快照 commit 待取）。
