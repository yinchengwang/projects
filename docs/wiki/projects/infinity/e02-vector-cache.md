---
project: infinity
feature: vector-cache
title: 磁盘向量缓存与竞速
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/inference/caching_layer.py
    symbols: [Cache, aget_complete, _pre_hash, _consume_queue]
  - path: libs/infinity_emb/infinity_emb/inference/queue.py
    symbols: [ResultKVStoreFuture, wait_for_response]
---
## 一句话职责

用 diskcache 把已算过的向量缓存在磁盘上，让缓存查询与模型推理「赛跑」，命中就直接完成 future、跳过 GPU 计算。

## 机制是什么

**`caching_layer.py` 文件头把机制说得非常直白**：

> This file contains the experimental code for retrieving and storing result of embeddings to diskcache which may reduce latency.

**`Cache` 类 docstring 更直接**：「wrapper around DiskCache. The Diskcache in infinity `races` against the model inference.」——**「竞速（race）」是原文用词，不是比喻**：每个请求的 future 同时被两条路径竞争写入——缓存查询路径若命中就 `item.complete(result)`，模型推理路径正常完成 future。先完成者胜出。

**缓存是可选的**：`BatchHandler.__init__` 里只有 `vector_disk_cache_path` 非空才 `Cache(cache_name=..., shutdown=...)`，否则 `cache = None`，`ResultKVStoreFuture(cache)` 也就不带缓存。**默认情况下缓存完全不启用**。

**缓存键是输入文本的字符串表示**：`_pre_hash(key)` 直接 `return str(key)`；`aget_complete` 里 `item_as_str = item.content.str_repr()`——**EmbeddingSingle 是 `sentence`、ReRankSingle 是 `query + document`、ImageSingle / AudioSingle 是伪造的 token 串**（见 C02 页）。缓存目录是 `MANAGER.cache_dir / "cache_vectors" f"cache_{cache_name}"`，`dc.Cache(dir, size_limit=2**28)`（256MB 上限），`expire=86400`（TTL 一天）。

## 怎么实现的

**`Cache.__init__` 先 `CHECK_DISKCACHE.mark_required()`**（diskcache 是可选依赖，缺失时启用缓存会显式失败），然后 `self._add_q = queue.Queue()`、`startup()` 提交 `_consume_queue` 到线程池。

**`_consume_queue` 是后台写入循环**：`while not self._shutdown.is_set()`，从 `_add_q` 取 `(k, v)`（`timeout=0.5`），`self._cache.add(key=self._pre_hash(k), value=v, expire=86400)`；退出时 `self._threadpool.shutdown(wait=True)`。**写入是异步的，不挡请求路径**。

**`aget_complete(item)` 是竞速核心**：

```python
item_as_str = item.content.str_repr()
result = await to_thread(self._get, self._threadpool, item_as_str)
if result is not None:
    if not item.future.done():
        await item.complete(result)
else:
    result_new = await item.get_result()
    await asyncio.sleep(1e-3)
    self._add_q.put((item_as_str, result_new))
```

**三个细节**：

1. `_get` 通过 `to_thread` 丢进线程池，避免 diskcache 的同步 IO 阻塞事件循环；
2. 命中时检查 `if not item.future.done()`——**若模型路径已经先完成，就不要覆盖结果**；
3. 未命中时 `await item.get_result()` 等模型结果，再 `await asyncio.sleep(1e-3)` 后把 `(key, value)` 放进写队列。

**接入点在 `ResultKVStoreFuture.wait_for_response`**：`if self._cache: asyncio.create_task(self._cache.aget_complete(item))`——缓存任务被 fire-and-forget 地创建，主路径 `return await item.future` 只等 future。**缓存逻辑对调用方完全透明**。

**`BatchHandler.overload_status()` 里的 `results_absolute=len(self._result_store)`** 会因 `ResultKVStoreFuture.__len__` 永远返回 0（docstring 标「deprecated」）而恒为 0——**这是一个已知的小退化**，缓存结果数不再计入队列状态。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/inference/caching_layer.py`（83 行）文件头「experimental code ... diskcache which may reduce latency」、`Cache` docstring「Diskcache in infinity `races` against the model inference」、`CHECK_DISKCACHE.mark_required()`、`dc.Cache(dir, size_limit=2**28)`、`expire=86400`、`_pre_hash` 直接 `str(key)`、`_consume_queue` 后台写、`aget_complete` 的 `if not item.future.done(): await item.complete(result)` 与 `await asyncio.sleep(1e-3)`；`queue.py`（92 行）`ResultKVStoreFuture.wait_for_response` 用 `asyncio.create_task(self._cache.aget_complete(item))` 后 `return await item.future`，`__len__` 返回 0 并标「deprecated」。

**架构推论：** 「缓存与推理竞速」让缓存命中省掉 GPU 计算，但引入了两个写入方竞争同一 future——**「先完成者胜出要靠 `future.done()` 守卫」**。
**架构推论：** 「缓存键用 `str_repr()`」让多模态走同一套缓存，但图像/音频的伪 token 串可能碰撞——**「统一键要防碰撞」**。
**架构推论：** 「写入异步、TTL 一天、256MB 上限」表明这是延迟优化而非持久化真相——**「缓存是加速层，不是数据源」**。
**架构推论：** 「`__len__` 恒 0」说明观测面退化——**「缓存命中率必须可测」**。

而有一处主核明显更强：**infinity 的缓存没有命中率、失效原因、容量使用的可查询指标**。**主核的 `pg_stat_io` / `EXPLAIN ANALYZE` 的 `Buffers: shared hit=N read=M` 能精确回答缓存命中与 IO；`VACUUM FULL` 能回收空间**——**「缓存效果必须可观测」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/inference/caching_layer.py` | `Cache` | diskcache 包装与竞速 |
| `libs/infinity_emb/infinity_emb/inference/caching_layer.py` | `aget_complete` | 命中完成 future / 未命中异步回填 |
| `libs/infinity_emb/infinity_emb/inference/caching_layer.py` | `_pre_hash` / `_consume_queue` | 键生成与后台写入 |
| `libs/infinity_emb/infinity_emb/inference/queue.py` | `ResultKVStoreFuture` / `wait_for_response` | 缓存任务 fire-and-forget 接入 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [diskcache 文档](https://grantjenks.com/docs/diskcache/)
- [Python `asyncio.create_task` 文档](https://docs.python.org/3/library/asyncio-task.html)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

磁盘向量缓存与主核（多模态数据库内核 `engine/db/`）在「**用缓存换延迟、但缓存不能成为真相**」上同构。

**「缓存与推理竞速」对应主核的 buffer pool。** 主核先查 buffer pool 命中则免磁盘 IO；infinity 先查 diskcache 命中则免 GPU 推理——**「快路径优先、慢路径兜底」**。
**「`future.done()` 守卫」对应主核的 MVCC 可见性判断。** 两个写方竞争时只认第一个有效结果——**「并发写要有仲裁」**。
**「TTL 与 256MB 上限」对应主核的 buffer pool 页淘汰与 `VACUUM FULL`。** 缓存有界且可回收——**「缓存必须有界」**。
**「异步写队列」对应主核的 WAL 异步刷盘。** 写不挡读路径——**「副作用后台化」**。
**「命中率不可测」对应主核的 `Buffers: hit/read`。** 主核能从 `EXPLAIN ANALYZE` 读出缓存效果，infinity 只有恒 0 的 `__len__`——**这是明确差距**。

对 agent 工程最直接的价值有五条。其一，**「快路径竞速」**：agent 先查缓存/记忆再调模型。其二，**「并发写用完成态仲裁」**：agent 多来源结果只认先到者。其三，**「缓存有界且可失效」**：agent 的记忆/缓存要有 TTL 与容量。其四，**「副作用后台化」**：agent 的缓存回填不挡主路径。其五，**「命中率要可观测」**：agent 的缓存效果必须能度量。
