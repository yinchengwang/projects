---
project: infinity
feature: dynamic-batching
title: 动态批处理与三段流水线
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/inference/batch_handler.py
    symbols: [BatchHandler, ModelWorker, _schedule, _publish_towards_model, _preprocess_batch, _core_batch, _postprocess_batch, spawn, shutdown, is_overloaded]
---
## 一句话职责

把并发请求按长度组装成动态 batch，用 pre / core / post 三条线程让 tokenize、GPU 推理、后处理互相重叠。

## 机制是什么

**`batch_handler.py` 文件头一句话点题**：「This file contains the dynamic batching logic of multiple requests」。这是 infinity 性能的核心——**动态 batching 让不同用户的请求在服务端自动合并成一次 GPU 前向**。

**两条并行的流水线**：

1. **请求侧**：`BatchHandler._schedule` 把输入转成 `AbstractSingle` → 取优先级 → 包装成 `PrioritizedQueueItem` 塞进 `CustomFIFOQueue` → `asyncio.gather` 等所有 future；
2. **执行侧**：`_publish_towards_model` 后台线程从优先队列 `pop_optimal_batches(self.max_batch_size, max_n_batches)`，把批次放进 `_publish_to_model_queue`（容量 8）；`ModelWorker` 的三条线程 `spawn()` 后分别处理 pre / core / post，结果经 `_result_queue` 由 `_subscribe_to_model` 异步回写 future。

**关键常量 `QUEUE_TIMEOUT = 0.5`**——所有队列 `get/put` 都用这个超时，让 shutdown 事件能被及时检查。**`batch_delay` 默认 5e-3（5ms）**，docstring 原文建议「Best result: setting to 1/2 the minimal expected time for core_encode method / 'gpu inference'. Dont set it above 1x minimal expected time of interence. Should not be 0 to not block Python's GIL.」——**这是从实测推理时间反推调度参数的明确证据**。

**`max_n_batches = 8`** 在 `_publish_towards_model` 里是硬编码：决定「一次拿几批出来排序」；注释解释「patience: do not pop a batch if `_publish_to_model_queue` still has item(s) left - until GPU starts processing the previous item - or if many items are queued anyhow」。这是**背压逻辑**：GPU 还没消化完就先等。

## 怎么实现的

**`_schedule` 的流程**（`batch_handler.py`）：`prios, usage = await self._get_prios_usage(list_queueitem)` → `inner_item = get_inner_item(type(list_queueitem[0]))` → 对每个 `(re, p)` 造 `inner_item(content=re, future=self.loop.create_future())` → `PrioritizedQueueItem(priority=p, item=inner)` → `self._queue_prio.extend(new_prioqueue)` → `await asyncio.gather(*[self._result_store.wait_for_response(item.item) ...])`。**每个请求一个 future，gather 一次性等齐**。

**`_get_prios_usage` 的分支**：`lengths_via_tokenize=False` 时直接 `get_lengths_with_tokenize([it.str_repr() ...])`（默认按字符长度）；`True` 时 `await to_thread(get_lengths_with_tokenize, self._threadpool, ..., tokenize=self.model_worker[0].tokenize_lengths)`——**把 tokenizer 调用丢到线程池，避免阻塞事件循环**，这正是 ST 后端要复制 tokenizer 的原因。

**`ModelWorker` 三段线程细节**：

- `_preprocess_batch`：`batch = self._input_q.get(timeout=QUEUE_TIMEOUT)` → `items_for_pre = [item.content.to_input() ...]` → `feat = self._model.encode_pre(items_for_pre)` → 放入 `_feature_queue`（容量 3）；若 `_feature_queue.qsize() > 2` 则 `time.sleep(self._batch_delay * 2)` 做随机退避；
- `_core_batch`：`core_batch = self._feature_queue.get(...)` → `self._last_inference = time.perf_counter()` → `embed = self._model.encode_core(feat)` → 放入 `_postprocess_queue`（容量 5）；
- `_postprocess_batch`：先检查 `self._postprocess_queue.empty() and self._last_inference < time.perf_counter() + self._batch_delay * 2` 时 `time.sleep(self._batch_delay)`——注释「give the CPU some time to focus on moving the next batch to GPU on the forward pass」，然后 `results = self._model.encode_post(embed)` → 放入 `_output_q`。

**`spawn()` 用 `self.loop = asyncio.get_event_loop()` 保存事件循环**，提交 `_publish_towards_model` 到线程池、创建 `_subscribe_to_model` 任务、再逐个 `worker.spawn()`。`shutdown()` 反过来：`self._shutdown.set()` → `await asyncio.to_thread(self._threadpool.shutdown)` → `self._push_task.cancel()`。**`ShutdownReadOnly` / `ThreadPoolExecutorReadOnly` 两个只读包装类**防止 worker 篡改共享的 shutdown 事件和线程池。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/inference/batch_handler.py`（625 行）文件头「dynamic batching logic of multiple requests」；`BatchHandler.__init__` docstring 对 `batch_delay` 写明「setting to 1/2 the minimal expected time for core_encode ... Should not be 0 to not block Python's GIL」；`QUEUE_TIMEOUT = 0.5`；`_publish_towards_model` 里 `max_n_batches = 8` 与「patience」注释；`ModelWorker.spawn()` 提交 `_preprocess_batch` / `_core_batch` / `_postprocess_batch`；`_postprocess_batch` 的 CPU/GPU 重叠 sleep 注释；`ShutdownReadOnly` / `ThreadPoolExecutorReadOnly` 只读包装。

**架构推论：** 「pre/core/post 分线程」用 CPU tokenize 与 GPU 前向重叠换吞吐，代价是队列容量（3/5/8）与 `batch_delay` 都需要调参——**「流水线化引入调度参数」**。
**架构推论：** 「backpressure（GPU 未消化完就不取新批）」防止无界堆积，但 `max_n_batches=8` 硬编码——**「背压阈值应可配置」**。
**架构推论：** 「每请求一个 asyncio.Future + gather」让 API 层保持同步语义，隐藏内部批处理——**「异步内核、同步外观」**。
**架构推论：** 「只读包装共享对象」用类型而非约定约束权限——**「共享状态要最小暴露」**。

而有一处主核明显更强：**infinity 的批处理内部状态只能通过 `OverloadStatus` 的三个数字粗略观察**。`queue_fraction` / `queue_absolute` / `results_absolute` 无法回答「当前批次怎么切的、哪条线程在等什么」；**主核 `pg_stat_activity.wait_event_type` 能回答等待原因、`EXPLAIN ANALYZE` 能回答执行路径与耗时、`VACUUM FULL` 的状态可查**——**「执行路径要能观测」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `BatchHandler` | 请求编排与批处理调度 |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `_schedule` | 请求入队并 gather future |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `_publish_towards_model` | 取批与背压 |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `ModelWorker` | 三段流水线执行器 |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `_preprocess_batch` / `_core_batch` / `_postprocess_batch` | tokenize / 推理 / 后处理 |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `spawn` / `shutdown` | 启停编排 |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `is_overloaded` | 队列压力判定 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [Python `asyncio` Future 文档](https://docs.python.org/3/library/asyncio-future.html)
- [Python `concurrent.futures` 文档](https://docs.python.org/3/library/concurrent.futures.html)
- [PostgreSQL `pg_stat_activity` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

动态批处理与主核（多模态数据库内核 `engine/db/`）在「**把多个请求合并成一次批量执行**」上同构。

**「动态 batching」对应主核的并行 Hash Join / 批量插入。** 主核把多行的连接/写入合成一批减少逐行开销；infinity 把多请求合成一次 GPU 前向——**「批量化摊薄单次固定成本」**。
**「pre/core/post 三段线程」对应主核的 L2/L3 分层。** 每层只依赖下层、输出给上层；三段线程也只按单向队列传递——**「职责单向流动」**。
**「背压（patience）」对应主核的 buffer pool 页淘汰。** 前者防止队列无界，后者防止内存无界——**「资源上限必须显式维护」**。
**`_last_inference` 计时对应 `EXPLAIN ANALYZE`。** 两者都用实测时间做调度决策（前者调 `batch_delay`，后者调代价模型）。
**「只读包装」对应主核的 `latch_lock()` / `latch_unlock()` 成对纪律。** 都是把共享资源的访问约束编码进类型/流程——**「约束要可执行」**。

对 agent 工程最直接的价值有五条。其一，**「批量化摊薄成本」**：agent 的多次工具调用能合并就合并。其二，**「流水线重叠 IO 与计算」**：agent 在等模型时并行做预处理。其三，**「背压要显式」**：agent 的任务队列要有上限与拒绝策略。其四，**「异步内核、同步外观」**：agent 内部并发不暴露给调用方。其五，**「共享状态最小暴露」**：agent 并发模块传只读视图而非裸对象。
