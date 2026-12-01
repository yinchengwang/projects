---
project: qanything
feature: vector-store
title: Milvus 向量存储与集合缓存
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/core/retriever/vectorstore.py
    symbols: [SelfMilvus, _should_flush, aadd_texts, VectorStoreMilvusClient]
  - path: qanything_kernel/connector/database/milvus/milvus_cache.py
    symbols: [MilvusLRUCache, evict, get, put]
---
## 一句话职责

把切好的子块写进按 `kb_id` 分区的 Milvus 集合、按表达式删除，并在在线部署下用 LRU 缓存管理已加载的集合，避免内存被所有用户集合撑爆。

## 机制是什么

文件里有两套面向不同部署形态的 Milvus 管理代码：

- **`SelfMilvus` / `VectorStoreMilvusClient`（本地版）**：继承 LangChain 的 `Milvus`，重写 `_create_collection`（用 `partition_key_field="kb_id"`、`num_partitions=64`）、`aadd_texts`（异步批量写入 + 计时）、`_should_flush` / `_milvus_flush`（定时/定量 flush 策略，但目前 `aadd_texts` 里 flush 调用被注释、实际每次都 `asyncio.create_task(asyncio.to_thread(self.col.flush))`）。
- **`MilvusLRUCache`（在线版）**：用 `OrderedDict` 做 LRU，`capacity` 控制上限；启动时 `update_cache` 遍历 `utility.list_collections()`，只收 `LoadState.Loaded` 的集合，到 `capacity * 0.7` 就停；`get` 会二次校验 load state（不在 Loaded 就剔除）、`move_to_end` 并 `load(_async=True)`；`evict` 弹出最久未用的集合并 `release()`。

**"分区 + LRU" 解决两个不同问题**：分区让单个集合里多知识库共存并按 `kb_id` 过滤；LRU 让在线服务只把热点集合留在内存里。

## 怎么实现的

**`SelfMilvus._should_flush` 的三条件 OR：** `inserted_since_last_flush >= flush_threshold`（10000）或 `time_since_last_flush >= flush_interval`（600 秒）或 `last_flush_time == 0`（首次）。`_milvus_flush` 用 `asyncio.create_task(asyncio.to_thread(self.col.flush))` 异步执行，立刻更新时间戳与计数。但源码在 `aadd_texts` 末尾写的是 `asyncio.create_task(asyncio.to_thread(self.col.flush))` 加两行注释 `# if self._should_flush(): # self._milvus_flush()`——**策略函数写好了但没接上，实际是每次 insert 都 flush**。这是一个明显的「设计未落地」痕迹。

**`aadd_texts` 的批量写入：** 先 `await self.embedding_func.aembed_documents(texts)` 并把耗时记进 `time_record['milvus_embedding_time']`；按 `batch_size=1000` 切批，每批 `await asyncio.to_thread(self.col.insert, insert_list, ...)` 拿到 `MutationResult.primary_keys`；`self.inserted_since_last_flush += end - i`。metadata 按 `self.fields` 过滤字段（`if key in keys`），写进 `insert_dict` 对应列——**只有集合 schema 里声明过的字段才会入库**。

**`_create_collection` 重写的关键差异：** metadata 模式若为 `self._metadata_field` 就建一个 `DataType.JSON` 字段，否则逐字段推断 dtype；文本字段 `VARCHAR max_length=65_535`；主键 `auto_id=True` 时 `INT64`，否则 `VARCHAR`；向量字段用 `infer_dtype_bydata(embeddings[0])` 带 dim；`CollectionSchema(..., partition_key_field=self._partition_key_field)`；`Collection(..., num_partitions=64)`。**分区键是 Milvus 的物理分区能力，不是简单的 metadata 过滤**。

**`VectorStoreMilvusClient.delete_expr` 的防御：** 先 `get_local_chunks(expr)` 通过线程池 `executor.submit(partial(self.local_vectorstore.get_pks, ...))` 查主键，若为空就 `return`（避免无谓删除），非空才 `self.local_vectorstore.delete(expr=expr)`。

**`MilvusLRUCache` 的一致性细节：** `get` 里除了 `move_to_end` 还调 `self.cache[collection_name].load(_async=True)`，注释「防止被其他workers释放了」；`put` 满容量先 `evict()` 再写入；`remove` 若集合不在缓存里，也新建一个 `Collection(name=...)` 再 `release()`，注释「防止在其他进程里load了」；`clear` 遍历 `release()` 后 `connections.disconnect('default')`。**这些细节说明在线版把多 worker 并发释放/加载当作真实风险处理**。

## 关键取舍

**源码事实：** `qanything_kernel/core/retriever/vectorstore.py`（301 行）中 `_should_flush` 定义了 10000 条 / 600 秒 / 首次三条件，但 `aadd_texts` 末尾实际是 `asyncio.create_task(asyncio.to_thread(self.col.flush))` 且 # 注释掉了 `_should_flush()` 调用；`_create_collection` 用 `num_partitions=64` 与 `partition_key_field=self._partition_key_field`；`aadd_texts` 的 metadata 写入按 `if key in keys` 过滤；`MilvusLRUCache.update_cache` 在 `len(self.cache) > self.capacity * 0.7` 时 break；`get` 里 `self.cache[collection_name].load(_async=True)  # 防止被其他workers释放了`。

**架构推论：** flush 策略「写了没接」说明性能调优未完成——每次 insert 都 flush 会带来额外 I/O，与 `flush_interval` 的设计意图冲突。

**架构推论：** `num_partitions=64` 是固定分区数，多知识库超过 64 个时无法继续隔离。

**架构推论：** `capacity * 0.7` 的预热上限给运行时留出 30% 空间，避免预热就把缓存撑满——这是有意识的余量设计。

**架构推论：** 多 worker 场景下 `load/release` 需要二次确认与主动 `release`，说明缓存的一致性依赖外部协调，不是强一致结构。

**而有一处主核明显更强：「缓冲写入与刷盘策略要可观测、可配置」。** PG 的 shared buffer 由 `shared_buffers` 配置，脏页写出由 checkpointer 统一管理，`pg_stat_bgwriter` 能看 buffers_backend / buffers_checkpoint / buffers_clean；QAnything 的 flush 策略代码存在但被绕过，且没有「上次 flush 时间、累计未 flush 条数」的运行时视图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/core/retriever/vectorstore.py` | `SelfMilvus` | 定制 Milvus 向量库（301 行文件） |
| `qanything_kernel/core/retriever/vectorstore.py` | `_should_flush` | 定时/定量 flush 策略（未接入） |
| `qanything_kernel/core/retriever/vectorstore.py` | `aadd_texts` | 异步批量写入 + 计时 |
| `qanything_kernel/core/retriever/vectorstore.py` | `VectorStoreMilvusClient` | 本地客户端，按表达式删除 |
| `qanything_kernel/connector/database/milvus/milvus_cache.py` | `MilvusLRUCache` | 在线集合 LRU 缓存 |
| `qanything_kernel/connector/database/milvus/milvus_cache.py` | `evict` / `get` / `put` | 淘汰、二次校验、写入 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：vectorstore.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/core/retriever/vectorstore.py)
- [Milvus 分区键文档](https://milvus.io/docs/use-partition-key.md)
- [PostgreSQL WAL 与检查点文档](https://www.postgresql.org/docs/current/wal-configuration.html)

## 与主核 / AI 的关系

向量存储与 LRU 缓存与主核在「**内存中的热点数据如何管理、写入何时落盘**」这个问题上同构——而 PG 的 shared buffer 与 checkpointer 是成熟答案。

**「Milvus 集合 LRU」对应 PG 的 shared buffer pool。** 两者都在有限内存里保留热点数据，`evict` 对应 clock sweep 淘汰；但 PG 的缓冲池以页为单位且有脏页标记与 WAL 保证，QAnything 的 LRU 以集合为单位，release 之后数据仍在磁盘（Milvus 自己管理持久化），**本质不同：PG 管的是一致性，QAnything 管的是内存占用**。

**「_should_flush 策略」对应 PG 的 checkpointer 与 `checkpoint_timeout` / `max_wal_size`。** 都是「积累到一定量或时间后刷盘」，但 PG 的策略生效且可查（`pg_stat_bgwriter`），QAnything 的策略被注释掉、每次 insert 都 flush。

**「kb_id 分区键」对应 PG 的 `PARTITION BY LIST/HASH`。** Milvus 的 `partition_key_field` 与 `num_partitions=64` 是物理分区，PG 的声明式分区还有约束排除与分区级索引；两者都服务于「按租户/知识库隔离」。

**「按 metadata 字段过滤写入」对应 PG 的列定义与 `pg_attribute`。** 只有 schema 声明过的字段才能入库，QAnything 靠 `if key in keys` 手工过滤，PG 由系统表强制。

**而有一处主核明显更强：「写入策略要能查询、能调优、能被验证生效」。** PG 有 `pg_settings.source` 看参数来源、有 `pg_stat_bgwriter` 看刷盘统计、有 `EXPLAIN ANALYZE` 看执行路径；QAnything 的 flush 策略写好了却没接上，从外部无从得知「到底刷没刷、按什么策略刷」。

对 agent 工程最直接的价值有五条。其一，**「按租户分区」**：多知识库/多用户要用分区键隔离。其二，**「热点缓存要有上限与淘汰」**：避免内存被所有集合撑爆。其三，**「并发 worker 下加载/释放要二次校验」**：不要相信别的进程的缓存状态。其四，**「策略函数写了就要接上」**：未接入的 flush 策略是隐藏的性能债。其五，**「写入策略要可观测」**：让 agent 能回答「数据到底落盘没有」。
