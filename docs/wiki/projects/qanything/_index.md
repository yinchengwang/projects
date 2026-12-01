---
project: qanything
page_type: overview
display_name: QAnything
repo: https://github.com/netease-youdao/QAnything
license: AGPL-3.0
language: Python
stars: 14214
stars_as_of: 2026-11-23
refs:
  - path: qanything_kernel/core/retriever/parent_retriever.py
    symbols: [SelfParentRetriever, ParentRetriever]
  - path: qanything_kernel/core/local_doc_qa.py
    symbols: [LocalDocQA, get_knowledge_based_answer]
  - path: qanything_kernel/utils/parse_pdf.py
    symbols: [pdf2paras, save_chunks_to_db]
  - path: qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py
    symbols: [process_data, check_and_process]
---
## 一句话职责

网易有道开源的可私有化部署本地知识库问答系统：把文档解析、向量化、检索、重排、LLM 生成拆成独立服务，由异步入库流水线与端到端问答流水线串起来。

## 机制是什么

**QAnything 的定位是「开箱即用的本地 RAG 系统」**，与「可替换组件平台」（如 kotaemon）不同——它围绕有道的 PDF 版面解析、embedding/rerank 模型与 OpenAI 兼容 LLM 构建了一条完整可用的流水线。

**架构分两层：**

- **`qanything_kernel/`（后端，222 py 文件/2.85 万行）**：`core/`（问答/检索/解析）、`connector/`（embedding/rerank/llm/mysql/milvus/faiss）、`dependent_server/`（embedding/rerank/ocr/pdf/insert 五个独立服务）、`utils/`（解析/切分/工具）、`qanything_server/`（Sanic API）；
- **`front_end/`（121 文件/2.27 万行）**：Web UI，不作为机制页题材。

**三个独有机制面：**

- **多层分块**（`parse_pdf.py`）：PDF 版面 JSON → para → 原始块 / `enriched_text` / `VIRT-` 虚拟块 / `SUB-` 句级子块——**检索粒度与生成粒度彻底分离**；
- **父子块混合检索**（`parent_retriever.py`）：子块进 Milvus 向量召回、父块回 MySQL docstore、ES 关键词结果去重后合流——**小块召回、大块喂 LLM**；
- **异步批处理与状态机**：embedding/rerank 服务端用 asyncio 队列凑批跑 ONNX；入库用 gray/yellow/green/red 状态机 + 按 worker 分片领取。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 文档摄入与切分（2 篇）**、**B 索引与检索（2 篇）**、**C 模型服务（2 篇）**、**D 问答编排（2 篇）**、**E 服务与工程化（2 篇）**。

**A 组讲「文档进入」。** PDF 解析那一篇讲 **`pdf2paras` 的 block 遍历与 REFERENCE 跳过**、*`splicing_info` 跨栏拼接与 Abstract 特判*、*字号决定空格的断词规则*、*`save_chunks_to_db` 的 real/enriched/VIRT/SUB 四类块*，*并按页数硬阈值控制 VIRT/SUB 的生成成本*。文件接入那一篇讲 **`LocalFileForInsert` 的十几种扩展名路由与分级容错**、*表格保头切片*、*`inject_metadata` 注入来源元数据*、*`ChineseTextSplitter` 的四级递进正则断句*。

**B 组讲「索引与检索」。** 父子检索那一篇讲 **子块向量召回 → `id_key` 回查父块 → 贴分**，*父块带表格不切分*、*headers 前缀同时参与召回与重排*、*ES 结果去重后合流并打 `retrieval_source` 标记*。向量存储那一篇讲 **`SelfMilvus` 的 `kb_id` 分区键 + 64 分区**、*批处理写入与 `time_record` 计时*、*_should_flush 写了却没接上的性能债*、*在线版 `MilvusLRUCache` 的多 worker load/release 一致性细节*。

**C 组讲「模型服务」。** 嵌入重排那一篇讲 **客户端分批 + 服务端 asyncio 队列凑批（0.01s 窗口）+ Future 精准回填**，*CPU/GPU provider 切换*、*sigmoid 拉伸后配 0.28 阈值*、*长文本滑窗取 max 聚合*。LLM 那一篇讲 **`AnswerResult` / `BaseAnswer` 抽象与实际实现脱节**、*SSE 风格流式输出与 DONE 信号*、*token 统计乘 1.1/1.2 余量*、*`RewriteQuestionChain` 的 temperature=0 + seed 确定性改写与 history 超预算裁剪*。

**D 组讲「问答编排」。** 问答流水线那一篇讲 **改写→检索→重排双阈值→FAQ 短路→流式生成→图文回填的完整链路**，*零结果重建 Milvus 客户端重试*、*FAQ 分数 0.9 粗筛 + 原文精确匹配*、*time_record 贯穿全流程*。上下文预算那一篇讲 **token 预算公式与逐篇裁剪**、*按 file_id 分组装 `<reference>`*、*整篇回取/表格补全写了却被提前 return 关掉*、*KD 树 + 加权几何平均定位图文*。

**E 组讲「服务与工程化」。** 入库 worker 那一篇讲 **gray/yellow/green/red 状态机**、`MOD(id, workers)` *分片与按分钟轮转*、*两段 300s 超时*、*Milvus 超时删除回滚*、*随机百分比假进度*。API 与安全那一篇讲 **Sanic 薄入口注册二十多个路由**、*启动单例 `LocalDocQA`*、*NFKC + 保留名 + realpath/commonpath 的路径安全护栏*。

**盘点范围**：整仓 364 个文本文件、约 5.52 万行；*`qanything_kernel/` 222 个 py 文件/2.85 万行为机制页来源*，*`front_end/` 2.27 万行与 `docs/`/`scripts/` 不建页*。

## 关键取舍

**QAnything 最重要的取舍是「一条完整流水线而非可替换组件平台」。** 每段都针对有道自有模型与服务优化，开箱可用但替换成本高。

**第二个取舍是「检索粒度与生成粒度分离」。** 多层分块 + 父子检索让召回与生成各用适合的粒度——这是 RAG 精度的核心保障。

**第三个取舍是「服务化拆得非常细」。** embedding / rerank / ocr / pdf / insert 各自是可独立启动的 Sanic 服务，便于按资源扩缩，但部署复杂度高。

**第四个取舍是「工程护栏多、可观测性弱」。** time_record 贯穿问答、状态机驱动入库，但都是单次/一次性数据；PG 风格的 `pg_settings.source` / `pg_stat_activity` / `EXPLAIN ANALYZE` 这类系统级视图缺失。

**与主核（多模态数据库内核）的关系**：**两者在「索引项回查主数据」「同一数据多视图」「异步写入与刷盘」「并发任务领取」「安全策略层次」五个问题上同构**，*但 QAnything 的映射多是应用层手工约定*。**PG 的 `ctid`/`pg_index.indisvalid`/`pg_settings.source`/`pg_stat_activity.wait_event_type`/`FOR UPDATE SKIP LOCKED`/`GRANT + row_security` 是主核明显更强的地方**。

**与 AI 工程的关系**：**QAnything 的十个机制对 agent 系统直接有用**。*其一，**「小块召回、大块生成」**——agent 检索用双粒度。*其二，**「一次解析、多种检索视图」**——agent 记忆多形态索引。*其三，**「碎请求凑批」**——agent 调 embedding/rerank 要队列化。*其四，**「精确问答短路」**——FAQ 直达省 LLM 成本。*其五，**「异步状态机 + 补偿」**——agent 长任务要可恢复。*其六，**「路径安全集中强制」**——agent 文件工具要防越狱。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/utils/parse_pdf.py` | `pdf2paras` / `save_chunks_to_db` | 多层分块 |
| `qanything_kernel/core/retriever/general_document.py` | `LocalFileForInsert` | 多格式接入 |
| `qanything_kernel/core/retriever/parent_retriever.py` | `SelfParentRetriever` | 父子混合检索 |
| `qanything_kernel/core/retriever/vectorstore.py` | `SelfMilvus` | 向量存储与分区 |
| `qanything_kernel/dependent_server/embedding_server/embedding_async_backend.py` | `EmbeddingAsyncBackend` | 嵌入异步凑批 |
| `qanything_kernel/core/chains/condense_q_chain.py` | `RewriteQuestionChain` | 多轮问题改写 |
| `qanything_kernel/core/local_doc_qa.py` | `LocalDocQA` | 端到端问答编排 |
| `qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py` | `process_data` | 异步入库状态机 |
| `qanything_kernel/utils/path_security.py` | `validate_filename` / `safe_join` | 路径安全 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything README（中文）](https://github.com/netease-youdao/QAnything/blob/master/README_zh.md)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [LangChain 文档](https://python.langchain.com/docs/introduction/)

## 与主核 / AI 的关系

QAnything 与主核（多模态数据库内核）在五个核心问题上给出同构但成熟度不同的答案——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，索引项回查主数据。** `SelfParentRetriever` 的子块 id → MySQL docstore 父块，对应 PG 的索引项 → 堆元组 `ctid`，**但 PG 的映射由系统维护并可 `REINDEX` 修复，QAnything 是手工约定**。

**其二，同一数据多视图。** `real_text`/`enriched_text`/`VIRT-`/`SUB-` 对应 PG 的堆行 + 多索引 + TOAST，**但 PG 有 `pg_index.indisvalid` 与 `pg_depend` 记录状态与派生关系，QAnything 只有 Redis 里的平级 key**。

**其三，异步写入与刷盘。** `EmbeddingAsyncBackend` 的队列凑批对应 PG 的 checkpointer 与 `commit_delay`，**但 PG 的 `pg_stat_bgwriter` 可查刷盘统计，QAnything 的 batch/窗口硬编码在代码里**。

**其四，并发任务领取。** `gray→yellow` 手工状态机对应 PG 的 `FOR UPDATE SKIP LOCKED`，**QAnything 靠取模分片规避竞态，跨 MySQL/Milvus 的一致性靠手工补偿**。

**其五，安全策略层次。** `safe_join` 在每个调用点防守，对应 PG 的 `pg_hba.conf` + `GRANT` + `row_security` 三层强制，**PG 的策略集中且可查询，QAnything 漏一处调用就有漏洞**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「系统当前处于什么状态、为什么这样、跑了什么」必须能回答。** PG 有 `pg_settings.source`（配置来源）、`pg_stat_activity.wait_event_type`（当前等待）、`EXPLAIN ANALYZE`（执行路径与耗时），QAnything 的 time_record 随单次响应即丢、功能开关用一行 `return` 静默关闭、batch 参数硬编码——**这三类信息缺失让 agent 难以诊断生产问题**。

**对 AI 工程，十个机制直接可用。** 其一，**「小块召回、大块生成」**：agent 检索用双粒度。其二，**「一次解析多视图」**：agent 记忆多形态索引。其三，**「碎请求凑批」**：agent 调模型服务要队列化。其四，**「精确问答短路」**：FAQ 直达省成本。其五，**「异步状态机 + 补偿」**：agent 长任务要可恢复。其六，**「路径安全集中强制」**：agent 文件工具要防越狱。其七，**「改写链要确定性」**：temperature=0 + seed。其八，**「优化开关要显式可查」**：不要静默关闭。其九，**「重试要记录根因」**：避免掩盖配置错误。其十，**「多源收敛到统一 Document」**：agent 工具输出要归一化 metadata。
