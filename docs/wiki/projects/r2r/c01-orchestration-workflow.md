---
project: r2r
feature: orchestration-workflow
title: Hatchet 工作流编排
page_type: feature
schema_version: 1
refs:
  - path: py/core/main/orchestration/hatchet/ingestion_workflow.py
    symbols: [HatchetIngestFilesWorkflow, hatchet_ingestion_factory, on_failure]
  - path: py/core/providers/orchestration/hatchet.py
    symbols: [HatchetOrchestrationProvider, register_workflows]
---
## 一句话职责

用 Hatchet 的 `@workflow` / `@step` / `@failure` 装饰器把摄取流程声明成可重试、可限流的 durable workflow。

## 机制是什么

**R2R 把「摄取一个文件」拆成有状态机语义的工作流**：`PARSING → AUGMENTING → EMBEDDING → STORING → SUCCESS`，失败时由 `on_failure` 统一标记 `FAILED`。

**`hatchet_ingestion_factory()` 是一个工厂函数**，在内部用装饰器「就地」定义工作流类：`@orchestration_provider.workflow(name="ingest-files", timeout="60m")` 声明工作流，`@orchestration_provider.step(retries=0, timeout="60m")` 声明步骤。

**`HatchetOrchestrationProvider` 是适配器**：把底层 `hatchet_sdk.Hatchet` 的 `workflow` / `step` / `on_failure_step` / `concurrency` 包装成统一接口——**业务代码只认 provider，不认 SDK**。

**限流是「按 key 分组的轮询」**：`@concurrency(max_runs=..., limit_strategy=GROUP_ROUND_ROBIN)` 的 key 由 `concurrency()` 方法返回——摄取工作流返回 `user.id`，图工作流返回 `collection_id`。

## 怎么实现的

`HatchetIngestFilesWorkflow` 的 `parse()` 步骤实际是一个**「大单体」**：不是每一步一个 `@step`，而是把解析、计数、摘要增强、嵌入、存储、状态推进**全塞进一个 `parse` 方法里顺序执行**：

```python
await self.ingestion_service.update_document_status(document_info, status=IngestionStatus.PARSING)
extractions_generator = self.ingestion_service.parse_file(document_info, ingestion_config)
...
if not ingestion_config.get("skip_document_summary", False):
    await service.update_document_status(document_info, status=IngestionStatus.AUGMENTING)
    await service.augment_document_info(...)
await self.ingestion_service.update_document_status(document_info, status=IngestionStatus.EMBEDDING)
...
await self.ingestion_service.update_document_status(document_info, status=IngestionStatus.SUCCESS)
```

**每一步之间靠 `update_document_status` 落盘状态**——**状态机在数据库里，不在工作流引擎里**。

`concurrency()` 有容错兜底：

```python
try:
    input_data = context.workflow_input()["request"]
    parsed_data = IngestionServiceAdapter.parse_ingest_file_input(input_data)
    return str(parsed_data["user"].id)
except Exception:
    return str(uuid.uuid4())
```

**拿不到用户 id 就用随机 UUID 当 key**——**宁可限流失效，也不让工作流启动失败**；源码注释写着「Possible bug in hatchet, the job can't find context.workflow_input() when rerun」。

`on_failure` 只做一件事：查回 document，若状态不是 `SUCCESS` 就标记 `FAILED`，并把 `context.step_run_errors()` 写进 metadata。

**`HatchetOrchestrationProvider.register_workflows()` 用 `Workflow.INGESTION` / `Workflow.GRAPH` 枚举分派**，延迟 import 对应工厂——**避免循环依赖**。`run_workflow()` 返回 `{"task_id": str(task_id), "message": ...}`，**只排队不等待结果**。

## 关键取舍

**源码事实：** `py/core/main/orchestration/hatchet/ingestion_workflow.py`（660 行）`hatchet_ingestion_factory` 用 `@workflow(name="ingest-files", timeout="60m")` 定义 `HatchetIngestFilesWorkflow`，`@step(retries=0, timeout="60m")` 定义 `parse`，`concurrency()` 返回 `user.id`（失败兜底随机 UUID），`on_failure` 把 `step_run_errors()` 写进 metadata；`parse` 方法内部顺序推进 `PARSING/AUGMENTING/EMBEDDING/STORING/SUCCESS` 五种状态。`py/core/providers/orchestration/hatchet.py`（106 行）`register_workflows` 按 `Workflow.INGESTION/GRAPH` 延迟 import 工厂，`run_workflow` 返回 task_id 与 message。

**架构推论：** 「状态落数据库而非工作流引擎」让 UI 能直接查文档进度——**状态与业务对象绑定**，但**工作流引擎自己的重试状态与文档状态可能不一致**。

**架构推论：** 「一个 step 包办全流程」让失败重试粒度很粗——`retries=0` 意味着**任何一步失败都要从头再来**。

**架构推论：** 「限流 key 兜底随机 UUID」牺牲了限流正确性换可用性——**重跑时可能绕过用户级并发限制**。

**架构推论：** 「适配器包装 SDK」让编排后端可替换——**但 `hatchet` 特有的 `Context` / `spawn_workflow` 仍泄漏到业务代码**。

**而有一处主核明显更强：「执行状态要能细粒度查询」。** R2R 只有 document 上的粗粒度 `ingestion_status` 枚举，**没有 PG 的 `pg_stat_activity.wait_event_type` 那种「当前卡在哪一步、等什么资源」的实时视图**——**「执行到哪、为什么慢」在主核是可查询的，R2R 不是**。

对 agent 工程最直接的价值有五条。其一，**「状态机落盘」**：agent 长任务进度要持久化。其二，**「适配器隔离 SDK」**：编排后端可替换。其三，**「限流按业务 key 分组」**：按用户/租户限流。其四，**「失败状态统一收敛」**：任何步骤失败都标记终态。其五，**「执行状态要细粒度可查」**：长任务要暴露当前步骤与等待原因。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/main/orchestration/hatchet/ingestion_workflow.py` | `hatchet_ingestion_factory` | 工作流工厂函数 |
| `py/core/main/orchestration/hatchet/ingestion_workflow.py` | `HatchetIngestFilesWorkflow` | 文件摄取工作流 |
| `py/core/main/orchestration/hatchet/ingestion_workflow.py` | `on_failure` | 失败状态统一收敛 |
| `py/core/providers/orchestration/hatchet.py` | `HatchetOrchestrationProvider` | Hatchet SDK 适配器 |
| `py/core/providers/orchestration/hatchet.py` | `register_workflows` | 按枚举延迟注册工作流 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/main/orchestration/hatchet/ingestion_workflow.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/main/orchestration/hatchet/ingestion_workflow.py)
- [R2R 源码：py/core/providers/orchestration/hatchet.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/providers/orchestration/hatchet.py)
- [Hatchet 工作流引擎文档](https://docs.hatchet.run/)

## 与主核 / AI 的关系

R2R 的工作流编排与主核在「**长任务的状态与可观测性**」这个问题上同构。

**「状态落数据库」对应 PG 的事务状态与 `pg_stat_activity.state`**——**执行状态与会话/对象绑定，可外部查询**。

**「按用户 id 限流」对应 PG 的 resource queue / `pg_locks` 的锁等待队列**——**按业务 key 控制并发**。

**「失败统一标记 FAILED」对应 PG 的事务回滚与 `pg_stat_activity` 的异常终止**——**终态一致**。

**「一个 step 包办全流程」对应 PG 的一个大事务**——**失败回滚粒度粗，无法从中间续**。

**「执行状态要细粒度可查」在主核里有教科书级对应：`pg_stat_activity.wait_event_type` 与 `pg_stat_statements`**——**「当前在等什么、历史上跑了什么、耗时多少」可查询**。R2R 的 `update_document_status` 只有粗粒度枚举，没有等待事件与耗时统计。

对 agent 工程最直接的价值有五条。其一，**「状态机落盘」**：长任务进度持久化。其二，**「适配器隔离 SDK」**：编排后端可替换。其三，**「限流按业务 key 分组」**：按用户/租户限流。其四，**「失败状态统一收敛」**：任何步骤失败都标记终态。其五，**「执行状态要细粒度可查」**：暴露当前步骤与等待原因。
