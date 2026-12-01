---
project: infinity
feature: priority-queue
title: 按 token 长度的优先队列
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/inference/queue.py
    symbols: [CustomFIFOQueue, pop_optimal_batches, ResultKVStoreFuture, wait_for_response]
  - path: libs/infinity_emb/infinity_emb/primitives.py
    symbols: [get_inner_item, EmbeddingInner, ReRankInner]
  - path: libs/infinity_emb/infinity_emb/transformer/utils.py
    symbols: [get_lengths_with_tokenize, length_tokenizer]
---
## 一句话职责

把请求按输入长度（默认字符数、可选 token 数）排序后切批，让同一批里的样本长度相近、padding 浪费最小。

## 机制是什么

**`CustomFIFOQueue` 名字叫 FIFO，实际是「按优先级取窗口再排序」**——docstring「Class which defines a custom ordering」。它持有 `self._queue: list[PrioritizedQueueItem]`、`threading.Lock` 和 `_sync_event`，`extend` 时加锁追加并 `set()` 事件。

**`pop_optimal_batches(size, max_n_batches=4, timeout=0.2)` 是核心**（`queue.py`）：

1. 若队列空，`if not self._sync_event.wait(timeout): return`——**最多等 0.2 秒**；
2. `size_batches = size * max_n_batches`，取前 `size_batches` 个、剩余留在队列（`self._queue = self._queue[size_batches:]`），队列空则 `clear()` 事件；
3. `if len(new_items_l) > size: new_items_l.sort()`——**取出的窗口按 `priority` 排序**；
4. 过滤 `if not mi.item.future.done()`（**跳过已被缓存完成或取消的项**）；
5. 每 `size` 个切一批 `yield`。

**「取窗口 → 排序 → 切批」的设计意图**：`docstring` 明说「pop batch up to size + continuous (sorted) from queue」。它不全局排序（太慢），而是在一个 `size × max_n_batches` 的窗口内排序——**局部最优换低延迟**。

**优先级来源有两种**：`length_tokenizer(_sentences)` 默认返回 `[len(i) for i in _sentences]`（字符长度）；`get_lengths_with_tokenize(_sentences, tokenize=...)` 返回 `(_lengths, sum(_lengths))`——**既是排序键，也是 usage（token 用量）**。当 `lengths_via_tokenize=True` 时，`BatchHandler._get_prios_usage` 把真正的 `tokenize_lengths` 传进去，按模型分词结果排序。

## 怎么实现的

**`primitives.py` 里的类型体系是队列机制的基础**：

- `AbstractSingle` 抽象基类要求 `str_repr()` 与 `to_input()`；`EmbeddingSingle.sentence`、`ReRankSingle(query, document)`、`PredictSingle`、`ImageSingle`、`AudioSingle` 各自实现；
- **`ReRankSingle.str_repr()` 返回 `self.query + self.document`**——重排按拼接后的总长度计价；
- `ImageSingle.str_repr()` 的 docstring 很有趣：「creates a dummy representation of the image to count tokens relative to shape」，返回 `f"an image is worth a repeated {'token' * self.image.height}"`——**用图像高度伪造 token 串来近似视觉 token 数**；`AudioSingle` 用 `len(self.audio)` 同理；
- `AbstractInner` 是 `@dataclass(order=True)`，`content` + `future`；`EmbeddingInner` / `ReRankInner` 等据此可比较；
- **`get_inner_item(single_type)` 用 `_type_to_inner_item_map` 把输入类型映射到 Inner 类型**，未知类型抛 `ValueError(f"Unknown type of input_single_item, {single_type}")`；
- `PrioritizedQueueItem` 是 `@dataclass(order=True)`，`priority: int` + `item: QueueItemInner = field(compare=False)`——**排序只比 priority，不比 item**。

**`ResultKVStoreFuture.wait_for_response(item)` 做两件事**：若 `self._cache` 存在，`asyncio.create_task(self._cache.aget_complete(item))` 启动缓存竞速；然后 `return await item.future`——**缓存逻辑完全不阻塞结果等待**。这就是缓存与推理「赛跑」的接入点。

**`OverloadStatus` 是 `@dataclass` 含 `queue_fraction` / `queue_absolute` / `results_absolute`**，由 `BatchHandler.overload_status()` 用 `len(self._queue_prio) / self._max_queue_wait` 等算出；`is_overloaded()` 是 `len(self._queue_prio) > self._max_queue_wait`——**队列长度直接决定 API 是否返回 429**。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/inference/queue.py`（92 行）`CustomFIFOQueue.pop_optimal_batches` 的 docstring「pop batch up to size + continuous (sorted) from queue」、`size_batches = size * max_n_batches`、窗口内 `sort()`、`if not mi.item.future.done()` 过滤；`ResultKVStoreFuture.wait_for_response` 用 `asyncio.create_task(self._cache.aget_complete(item))` 后 `return await item.future`；`libs/infinity_emb/infinity_emb/primitives.py`（458 行）`ImageSingle.str_repr()`「an image is worth a repeated ... token」、`get_inner_item` 类型映射、`PrioritizedQueueItem(order=True, compare=False)`；`transformer/utils.py` `length_tokenizer` / `get_lengths_with_tokenize`。

**架构推论：** 「窗口内排序而非全局排序」是有意的 O(n) 取舍——**局部最优换低延迟**，适合在线服务。
**架构推论：** 「用 dataclass order 做排序键」把比较逻辑集中到类型定义，避免散落的 key 函数——**「排序契约写在类型上」**。
**架构推论：** 「图像/音频用字符串长度伪造 token 数」是近似估算，能让多模态走同一条优先队列，但精度有限——**「统一抽象需要统一的计价口径」**。
**架构推论：** 「过滤 future.done() 项」让缓存命中项不被重复送进 GPU——**「队列与缓存要共享完成状态」**。

而有一处主核明显更强：**infinity 的队列只有长度指标，没有「为什么这条排前面」的可查询视图**。`OverloadStatus` 的三个数字无法回答排序键是什么；**主核 `EXPLAIN ANALYZE` 展示执行顺序与行数、`pg_locks` 展示等待关系、`pg_stat_activity.wait_event_type` 展示等待原因**——**「调度决策要能解释」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/inference/queue.py` | `CustomFIFOQueue` | 优先队列容器 |
| `libs/infinity_emb/infinity_emb/inference/queue.py` | `pop_optimal_batches` | 窗口排序与切批 |
| `libs/infinity_emb/infinity_emb/inference/queue.py` | `ResultKVStoreFuture` / `wait_for_response` | future 等待与缓存竞速接入 |
| `libs/infinity_emb/infinity_emb/primitives.py` | `get_inner_item` | 输入类型到 Inner 类型映射 |
| `libs/infinity_emb/infinity_emb/primitives.py` | `EmbeddingInner` / `ReRankInner` | 可比较的结果持有者 |
| `libs/infinity_emb/infinity_emb/transformer/utils.py` | `get_lengths_with_tokenize` / `length_tokenizer` | 优先级与 usage 计算 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [Python `dataclasses` order 文档](https://docs.python.org/3/library/dataclasses.html)
- [Hugging Face Tokenizers 截断文档](https://huggingface.co/docs/tokenizers/pipeline)
- [PostgreSQL `pg_locks` 文档](https://www.postgresql.org/docs/current/view-pg-locks.html)

## 与主核 / AI 的关系

优先队列与主核（多模态数据库内核 `engine/db/`）在「**如何让相似的请求一起被处理**」上同构。

**「按长度排序切批」对应主核的排序/索引扫描。** PG 按索引键顺序读页面减少随机 IO；infinity 按长度顺序组批减少 padding——**「排序是为了减少浪费」**。
**「窗口内排序」对应主核的 `EXPLAIN` 与代价上限。** 两者都在有限预算内做局部最优，而非全局最优——**「在线系统接受近似」**。
**「优先级即 usage」对应主核的 `pg_stat_activity` 统计视图。** 同一份数据既用于调度也用于计量——**「计价口径与调度口径统一」**。
**「多模态用字符串伪造 token 数」对应主核的 TOAST 与类型输入函数。** 不同形态统一成可比较的中间表示——**「异构输入归一化」**。
**「future.done() 过滤」对应主核的 MVCC 可见性判断。** 已完成的项不再处理，正如已删除的元组不再可见——**「状态标记驱动跳过」**。

对 agent 工程最直接的价值有五条。其一，**「按代价排序批处理」**：agent 把相似复杂度任务放一起。其二，**「局部最优换低延迟」**：agent 调度不要追求全局最优。其三，**「排序键写在类型上」**：agent 任务对象自带比较契约。其四，**「异构输入统一计价」**：agent 的工具调用量要有统一口径。其五，**「完成态要共享」**：agent 缓存与队列用同一完成信号。
