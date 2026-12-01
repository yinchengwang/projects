---
project: private-gpt
feature: node-store-dedup
title: 节点存储与哈希去重
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/node_store/node_store_component.py
    symbols: [NodeStoreComponent, _simple_index_store, _postgres_index_store, register_index_store, get_nodes, filtered_nodes]
  - path: private_gpt/components/ingest/ingest_component.py
    symbols: [IngestComponent, retrieve_ingested_nodes, parse_file_into_nodes, transform_file_into_nodes]
---
## 一句话职责

在文件进入解析前按内容哈希查找已有节点以跳过重复摄取，并把节点索引存储抽象成 simple/postgres 两种可注册后端。

## 机制是什么

**private-gpt 的「去重」发生在解析之前，而不是写入之后。** `IngestComponent.parse_file_into_nodes` 第一件事就是 `exists, nodes = self.retrieve_ingested_nodes(artifact, collection, file_info)`，若 `exists` 则直接返回已有节点，完全跳过昂贵的解析与向量化。**这是「按内容定址的幂等摄取」**。

**`retrieve_ingested_nodes` 有两级查找。** 先检查 `file_info.hash`，空哈希直接返回 `(False, None)`；然后用 `MetadataKeys.FILE_HASH.value` 加 `FilterOperator.EQ` 构造 filter，第一级在「同一 artifact/collection」内查（`artifacts=[artifact]`, `limit=1`, `FilterCondition.AND`），命中就记「Artifact is already ingested in the node store. Skipping.」并返回 `(True, [])`；第二级仅在 `_enable_reuse_generated_nodes_before`（来自 `settings.data.enable_reuse_generated_nodes_before`）为真时跨 artifact 查（`artifacts=None`），命中后按 `artifact_collection` 分组、`grouped_nodes.popitem()` 任取一组，**把该组节点的 `ARTIFACT_ID` / `COLLECTION` metadata 改写成新值后返回**——「复用其他文件的解析结果，只换归属标签」。

**节点索引存储有两个内置实现。** `_simple_index_store` 用 LlamaIndex 的 `SimpleIndexStore.from_persist_dir(persist_dir=str(local_data_path / collection))`，找不到就 `FileNotFoundError` 时新建一个 `SimpleIndexStore()`；`_postgres_index_store` 延迟 import `PostgresIndexStore` 与 `PatchedPostgresKVStore`，用 `LazyPostgresFactory.get_instance(settings)` 拿连接，构造 `PatchedPostgresKVStore(client.sync_session, client.async_session, table_name=collection, schema_name="zgptnode")`，再包成 `PostgresIndexStore(kv_store)`。**依赖缺失时用 `format_missing_dependency_message(..., extras="nodestore-postgres")` 给出安装提示**。

**注册表同样可写**：`_PROVIDERS = {"simple": ..., "postgres": ...}`，`register_index_store(name, provider)` 直接赋值覆盖。`NodeStoreComponent.index_store(collection)` 按 `settings.node_store.index_store` 查表，不支持则抛带 `Available: ...` 的 `ValueError`。

## 怎么实现的

**`IngestComponent` 是 `@singleton`**，注入 `Settings`、`NodeStoreComponent`、`LLMComponent`、`EmbeddingComponent`、`ParseComponent`。`transform_file_into_nodes` 里先用 `calculate_parsing_timing(file_size, pages)` 得到 `(interval, jitter)`，在 `notify_progress(status_class=ParseProgressStatus)` 上下文里调 `parse_component.file_to_nodes(...)`，然后检查 `node_store_component.max_nodes`（来自 `settings.data.max_num_nodes or None`）——超限就抛 `InvalidFileError(errors=[IngestionParseErrors.PARSING_FAILURE])`。**进度通知、节点上限、去重是同一个摄取事务里的三道关**。

**`IngestComponent` 从构造就持有两个开关**：`_generate_fake_percentage = settings.data.enable_fake_progress` 与 `_enable_reuse_generated_nodes_before`。前者控制是否生成「假百分比」进度（因为解析耗时不可预测），后者控制是否跨文件复用节点。**两个开关都来自配置，说明「进度体验」与「去重策略」都被视为可运维的维度**。

**`NodeStoreComponent.get_nodes` 对向量存储有能力探测**：`vector_store = self._vector_store_component.vector_store(collection)`，若为 None 抛「Vector store for collection ... not found」，若没有 `get_nodes` 属性则抛「... does not support get_nodes」——**「能力要被显式检查」而不是假设所有后端都支持**。artifact 过滤用 `MetadataFilters` 追加后交给底层 store。

**`filtered_nodes`（被 IngestComponent 调用）集中了过滤逻辑**：它把 collection、artifacts、filter_dicts、limit、filter_condition 组合起来调用底层向量存储的过滤接口。**去重查找与检索共用同一套过滤原语**，避免两套实现漂移。

## 关键取舍

**源码事实：** `private_gpt/components/ingest/ingest_component.py`（287 行）的 `retrieve_ingested_nodes` docstring 是「Try to find if exists a node with the same hash in the node store.」，第二级查找的注释原文「Found existing nodes with the same hash and different artifact in the node store.」；跨 artifact 复用时代码执行 `node.metadata[MetadataKeys.ARTIFACT_ID.value] = artifact` 与 `node.metadata[MetadataKeys.COLLECTION.value] = collection`。`private_gpt/components/node_store/node_store_component.py`（278 行）定义 `IndexStoreProvider = Callable[[Settings, str], BaseIndexStore]`、`_PROVIDERS = {"simple": _simple_index_store, "postgres": _postgres_index_store}`；`_postgres_index_store` 用 `schema_name="zgptnode"` 与 `table_name=collection`。

**架构推论：** 「解析前去重」节省的是最昂贵的解析+嵌入成本，但**依赖哈希覆盖所有影响解析的配置**——若切分器或 reader 版本变了，相同哈希会错误地复用旧节点。

**架构推论：** 「跨 artifact 复用 + 改写 metadata」很激进：`grouped_nodes.popitem()` 任取一组，**没有校验被复用节点的内容是否真的与新文件一致**（只靠哈希相等）。

**架构推论：** 「能力探测先于调用」让不同向量后端可以渐进支持 `get_nodes`，比统一接口更宽容。

**架构推论：** 「进度假百分比可配置」承认解析耗时不可预测，用用户体验层面的近似替代准确进度——**工程务实但可观测性有损**。

**而有一处主核明显更强：「去重键要与数据版本绑定且可验证」。** private-gpt 用内容哈希但**不把 reader/切分器版本纳入哈希**；PG 的 `UNIQUE` 约束在存储层强制唯一，`pg_constraint` 可查询约束定义，`EXPLAIN ANALYZE` 可验证查询是否用了唯一索引。

对 agent 工程最直接的价值有五条。其一，**「摄取要幂等」**：内容哈希前置去重。其二，**「去重键要覆盖所有影响结果的因素」**：包含解析器版本。其三，**「后端能力要探测」**：不要假设所有实现都支持同一操作。其四，**「跨文档复用要谨慎」**：改写归属标签前要验证内容。其五，**「约束要在存储层强制」**：唯一性不能只靠应用层查找。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/node_store/node_store_component.py` | `NodeStoreComponent` | 节点存储组件 |
| `private_gpt/components/node_store/node_store_component.py` | `_simple_index_store` | 本地 simple 后端 |
| `private_gpt/components/node_store/node_store_component.py` | `_postgres_index_store` | postgres 后端（带补丁 KV） |
| `private_gpt/components/node_store/node_store_component.py` | `register_index_store` | 扩展注册 |
| `private_gpt/components/node_store/node_store_component.py` | `get_nodes` | 带能力探测的节点读取 |
| `private_gpt/components/ingest/ingest_component.py` | `IngestComponent` | 摄取编排 |
| `private_gpt/components/ingest/ingest_component.py` | `retrieve_ingested_nodes` | 两级哈希去重 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 摄取组件源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/ingest/ingest_component.py)
- [PostgreSQL 唯一约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

## 与主核 / AI 的关系

private-gpt 的节点哈希去重与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**同一份内容不要存两遍**」这个问题上同构。

**「解析前哈希去重」在主核里有对应：PG 的 `UNIQUE` 索引与 `INSERT ... ON CONFLICT DO NOTHING`。** 两者都试图在昂贵的写入前判定「已存在」；**但 PG 的唯一性由 `pg_constraint` 在存储层强制，private-gpt 只是应用层的 filter 查询**——并发摄取时可能出现竞态重复。

**「跨 artifact 复用并改写 metadata」在主核里有对应：视图的 `INSTALL` 规则与物化视图刷新。** 都是「复用已有结果、换一个对外身份」，但 PG 的依赖关系记录在 `pg_depend`，**private-gpt 改完 metadata 后没有记录来源关系**。

**「能力探测（hasattr get_nodes）」在主核里有对应：`pg_am.amcanorder` / `amcanreturn` 等能力标志。** **「后端能力要可查询」是共同纪律**。

**「进度假百分比」在主核里有对应：`pg_stat_progress_create_index` 与 `VACUUM` 进度视图。** PG 提供**真实可查询的进度**，private-gpt 承认无法精确计量而用假百分比——**这是可观测性上的差距**。

**而有一处主核明显更强：「去重键要与数据版本绑定且可验证」。** private-gpt 的哈希不含 reader/切分器版本，**配置变了仍会复用旧节点**；PG 的唯一索引定义可从 `pg_indexes` 查询，`EXPLAIN ANALYZE` 可验证是否走索引。

对 agent 工程最直接的价值有五条。其一，**「摄取要幂等」**：内容哈希前置去重。其二，**「去重键要覆盖所有影响结果的因素」**：含解析器版本。其三，**「后端能力要探测」**：渐进支持。其四，**「跨文档复用要谨慎」**：验证内容再改写标签。其五，**「约束要在存储层强制」**：唯一性不能只靠应用层查找。**
