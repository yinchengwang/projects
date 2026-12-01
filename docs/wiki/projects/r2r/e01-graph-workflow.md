---
project: r2r
feature: graph-workflow
title: 图谱抽取与社区构建工作流
page_type: feature
schema_version: 1
refs:
  - path: py/core/main/orchestration/hatchet/graph_workflow.py
    symbols: [GraphExtractionWorkflow, GraphClusteringWorkflow, GraphDeduplicationWorkflow]
  - path: py/shared/abstractions/graph.py
    symbols: [GraphExtraction, GraphCreationSettings]
---
## 一句话职责

把 R2R 的「从文档抽实体关系到聚社区、生成社区摘要、去重实体」拆成四个可重试、可并发的工作流。

## 机制是什么

**图谱构建是 R2R 区别于普通 RAG 的独有面**：它不只切 chunk 建向量索引，还用 LLM 从文档里抽实体/关系，聚类成社区并生成摘要。

**`hatchet_graph_search_results_factory()` 定义四个工作流**（540 行文件）：

- **`GraphExtractionWorkflow`**（`name="graph-extraction"`, timeout=360m）：从文档抽实体关系；
- **`GraphClusteringWorkflow`**（`name="graph-clustering"`）：图谱聚类 + 生成社区摘要；
- **`GraphCommunitySummarizerWorkflow`**：单个社区的摘要生成；
- **`GraphDeduplicationWorkflow`**：实体去重。

**实体关系抽取支持「按文档 fan-out」**：若给了 `collection_id` 但没给 `document_id`，会查出该集合下所有文档，**对每个文档 `context.aio.spawn_workflow("graph-extraction", ...)` 派生子工作流**——**集合级构建自动拆成文档级并行任务**。

## 怎么实现的

**`get_input_data_dict()` / `convert_to_dict()` 是「工作流序列化边界」**：Hatchet 的输入必须是 JSON 可序列化值，所以入口把 `"document_id"` / `"collection_id"` / `"graph_id"` 字符串还原成 `uuid.UUID`，把 `graph_creation_settings` 从 JSON 字符串 `json.loads` 回来，并把 `generation_config` 字典还原成 `GenerationConfig`；**若 `generation_config.model` 为空，回退到 `service.config.app.fast_llm`**。

**反向的 `convert_to_dict()` 把 UUID 转字符串、pydantic 对象转 dict**，递归处理嵌套 dict/list——**双向转换器是跨工作流边界的必备设施**。

`GraphClusteringWorkflow` 的状态守卫：

```python
workflow_status = await ...get_workflow_status(id=collection_id, status_type="graph_cluster_status")
if workflow_status == GraphConstructionStatus.SUCCESS:
    raise R2RException("Communities have already been built for this collection. To build communities again, first reset the graph.", 400)
```

**已经构建过就直接拒绝，要求先 reset**——**防止重复构建产生重复社区**。聚类步骤失败时把 `graph_cluster_status` 标 `FAILED`。

`graph_search_results_community_summary` 步骤展示了**批量派生**：从上一步骤拿 `num_communities`，`parallel_communities = min(100, num_communities)`，`total_workflows = ceil(num/communities/parallel)`，**每批最多 100 个社区派生一个 `graph-community-summarization` 子工作流**，用 `key=f"{i}/{total_workflows}_community_summary"` 标识，最后 `asyncio.gather` 等全部完成。

**四个工作流都声明 `retries=1` 与 `timeout="360m"`**——**长耗时 LLM 任务给足超时，允许一次重试**。

`py/shared/abstractions/graph.py` 定义 `GraphExtraction`（抽提取结果）、`Entity` / `Relationship` / `Community`，以及 `GraphCreationSettings` / `GraphEnrichmentSettings`——**设置对象随工作流输入传递**。

## 关键取舍

**源码事实：** `py/core/main/orchestration/hatchet/graph_workflow.py`（540 行）四个工作流 `GraphExtractionWorkflow` / `GraphClusteringWorkflow` / `GraphCommunitySummarizerWorkflow` / `GraphDeduplicationWorkflow`；`get_input_data_dict` 把 UUID 字符串还原成 UUID、`json.loads` 设置、model 为空回退 `fast_llm`；聚类步骤查 `graph_cluster_status`，已 SUCCESS 则抛 400「first reset the graph」；社区摘要按 `min(100, num_communities)` 分批 spawn 子工作流；四个步骤均 `retries=1, timeout="360m"`。`py/shared/abstractions/graph.py`（258 行）定义 `GraphExtraction` / `Entity` / `Relationship` / `Community` / `GraphCreationSettings`。

**架构推论：** 「双向序列化转换器」是工作流边界的必要成本——**每次加一个输入类型都要同时改两个方向**。

**架构推论：** 「集合级 fan-out 到文档级」让并行度自动随文档数扩展——**但子工作流数无上限，可能压垮 Hatchet 队列**。

**架构推论：** 「已构建就拒绝」把幂等性交给显式 reset——**比静默重建安全，但增加用户操作负担**。

**架构推论：** 「批处理 100 个社区派生」是并发与开销的折中——**批太大单工作流耗时久，批太小工作流数量爆炸**。

**而有一处主核明显更强：「构建状态要可查询且可并发控制」。** R2R 的 `graph_cluster_status` 只是 document 表上的一个枚举字段，**没有 PG 的 `pg_locks` 那种「谁在构建、持有什么锁、等谁」的视图**——**「并发构建的冲突与等待关系」在主核是可查询的，R2R 不是**。

对 agent 工程最直接的价值有五条。其一，**「工作流输入双向序列化」**：agent 跨进程调用要显式转换边界类型。其二，**「集合级 fan-out」**：大任务自动拆子任务。其三，**「已构建拒绝 + 显式 reset」**：幂等要显式表达。其四，**「批处理并发」**：限制子任务批大小。其五，**「构建状态与锁要可查询」**：agent 长任务的并发冲突要可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/main/orchestration/hatchet/graph_workflow.py` | `GraphExtractionWorkflow` | 文档级实体关系抽取 |
| `py/core/main/orchestration/hatchet/graph_workflow.py` | `GraphClusteringWorkflow` | 聚类 + 社区摘要派生 |
| `py/core/main/orchestration/hatchet/graph_workflow.py` | `GraphDeduplicationWorkflow` | 实体去重 |
| `py/shared/abstractions/graph.py` | `GraphExtraction` | 抽取结果抽象 |
| `py/shared/abstractions/graph.py` | `GraphCreationSettings` | 图谱构建设置 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/main/orchestration/hatchet/graph_workflow.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/main/orchestration/hatchet/graph_workflow.py)
- [R2R 源码：py/shared/abstractions/graph.py](https://github.com/SciPhi-AI/R2R/blob/main/py/shared/abstractions/graph.py)
- [GraphRAG 论文（arXiv:2404.16130）](https://arxiv.org/abs/2404.16130)

## 与主核 / AI 的关系

R2R 的图谱工作流与主核在「**长任务的拆分、状态与并发**」上同构。

**「集合级 fan-out 到文档级」对应 PG 的并行 Hash Join 的 worker 分配**——**大任务拆给多个执行单元**。

**「双向序列化转换器」对应 PG 的 `COPY` 与类型输入输出函数**——**跨边界要显式转换表示**。

**「已构建拒绝 + reset」对应 PG 的 `REINDEX` 与 `pg_index.indisvalid`**——**重建是显式操作**。

**「社区摘要批处理」对应 PG 的 `maintenance_work_mem` 限制**——**批量大小受资源约束**。

**「构建状态与锁要可查询」在主核里有教科书级对应：`pg_locks` / `pg_stat_activity.wait_event_type`**——**「谁在构建、等什么、冲突在哪」可查询**。R2R 只有 document 上的状态枚举。

对 agent 工程最直接的价值有五条。其一，**「工作流输入双向序列化」**：跨进程调用显式转换。其二，**「集合级 fan-out」**：大任务拆子任务。其三，**「已构建拒绝 + 显式 reset」**：幂等显式表达。其四，**「批处理并发」**：限制批大小。其五，**「构建状态与锁要可查询」**：并发冲突可观测。
