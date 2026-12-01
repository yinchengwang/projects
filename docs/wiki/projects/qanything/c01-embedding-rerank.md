---
project: qanything
feature: embedding-rerank
title: 嵌入与重排的异步批处理
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/dependent_server/embedding_server/embedding_async_backend.py
    symbols: [EmbeddingAsyncBackend, process_queue, embed_documents]
  - path: qanything_kernel/dependent_server/rerank_server/rerank_async_backend.py
    symbols: [RerankAsyncBackend, tokenize_preproc, sigmoid, get_rerank_async]
  - path: qanything_kernel/connector/embedding/embedding_for_online_client.py
    symbols: [YouDaoEmbeddings, aembed_documents]
  - path: qanything_kernel/connector/rerank/rerank_for_online_client.py
    symbols: [YouDaoRerank, arerank_documents]
---
## 一句话职责

把高并发的嵌入/重排小请求通过 asyncio 队列凑成大 batch，交给线程池里的 ONNX 模型一次推理，再用 Future 精确回填每个请求的结果。

## 机制是什么

QAnything 把 embedding 与 rerank 做成**独立部署的服务**（`dependent_server/embedding_server/` 与 `dependent_server/rerank_server/`），并在应用侧提供 HTTP 客户端（`connector/embedding/`、`connector/rerank/`）。核心机制有几层：

- **客户端批处理**：`YouDaoEmbeddings.aembed_documents` 按 `LOCAL_RERANK_BATCH` 切批、`asyncio.gather` 并发 POST；`YouDaoRerank.arerank_documents` 同样切批，但**按 batch 顺序把分数写回原下标**并排序。
- **服务端异步队列**：`EmbeddingAsyncBackend.process_queue` / `RerankAsyncBackend.process_queue` 用 `asyncio.Queue` 收请求，`while len(batch) < batch_size` 循环里 `await asyncio.wait_for(queue.get(), timeout=0.01)` 凑批，超时就停；然后 `loop.run_in_executor(executor, ...)` 把推理扔到线程池。
- **mini_batch=1 入队、Future 回填**：调用方把文本逐个放进队列，每个都带一个 `asyncio.Future`；后台攒够一批推理后，按 `start:end` 切片 `future.set_result(result[start:end])` 精确回填。
- **重排的长文本切片**：`RerankAsyncBackend.tokenize_preproc` 对超长 passage 按 `max_length - len(query) - 2` 窗口滑动切分，`overlap_tokens = min(self.overlap_tokens, max_passage_inputs_length * 2 // 7)`，多个切片共享同一 pid，最后 `merge_tot_scores[pid] = max(...)`。

**核心矛盾是「模型推理要大批次才高效」vs「上游请求是小而碎的」**——异步队列是把两者解耦的标准手段。

## 怎么实现的

**`EmbeddingAsyncBackend.embed_documents` 的归一化：** tokenizer `padding=True, truncation=True, max_length=LOCAL_EMBED_MAX_LENGTH`，推理取 `outputs_onnx[0][:, 0]`，然后 `np.linalg.norm(..., axis=1, keepdims=True)` 做 L2 归一化返回 list。**归一化在服务端做，保证向量可直接用余弦相似度**。

**CPU vs GPU 的 batch 差异（在 `__init__`）：** CPU 用 `CPUExecutionProvider` + `batch_size = LOCAL_EMBED_BATCH`（配置）；GPU 用 `'CUDAExecutionProvider', 'CPUExecutionProvider'` 双 provider + 固定 `batch_size = 16`。`onnxruntime.SessionOptions` 设 `GraphOptimizationLevel.ORT_ENABLE_ALL`。

**`process_queue` 的 0.01 秒超时：** 内层循环用 `wait_for(queue.get(), timeout=0.01)`，凑满 `batch_size` 就跳出，否则 `asyncio.TimeoutError` 时带着已有 batch 继续走；无请求时 `await asyncio.sleep(0.1)` 让出 CPU。这是「低延迟 + 高吞吐」的典型 trade-off——0.01 秒是人为设定的凑批窗口。

**重排的 `sigmoid` 做了分数拉伸：** `scores = 1/(1+np.exp(-x))` 之后 `np.clip(1.5*(scores-0.5)+0.5, 0, 1)`——**把 sigmoid 输出从 (0,1) 拉伸到更两极分化**，这与下游 `local_doc_qa.py` 里 `score >= 0.28` 的硬阈值配合。

**`tokenize_preproc` 的合并细节：** `merge_inputs` 在 query 与 passage 之间、passage 末尾各插一个 `sep_id`，并给 `attention_mask` 补 1、`token_type_ids` 补 1（值是 1）表示 passage 段。长文本滑动时 `start_id = end_id - overlap_tokens if end_id < passage_inputs_length else end_id`。`get_rerank_async` 把切片分数按 pid 取 max 聚合——**「取最相关窗口的分数代表整段」**。

**客户端的 `_process_query`：** `embedding_for_online_client.py` 里同步路径会过滤掉以 `![figure]` / `![equation]` 开头的行（异步 `aembed_documents` 没做这个过滤，这是一个不一致点）。`YouDaoRerank.arerank_documents` 里若任一 batch 返回 None 就直接 `return source_documents`（不排序、不打乱），是一种软失败。

## 关键取舍

**源码事实：** `qanything_kernel/dependent_server/embedding_server/embedding_async_backend.py`（90 行）中 `process_queue` 用 `wait_for(self.queue.get(), timeout=0.01)` 凑批；`embedding_for_online_client.py` 的 `_process_query` 过滤 `![figure]/![equation]` 行，但 `aembed_documents` 未调用它；`rerank_async_backend.py` 的 `sigmoid` 做 `np.clip(1.5*(scores-0.5)+0.5, 0, 1)`，`tokenize_preproc` 的 `overlap_tokens = min(self.overlap_tokens, max_passage_inputs_length * 2 // 7)`，`get_rerank_async` 用 `merge_tot_scores[pid] = max(...)`；`YouDaoRerank.arerank_documents` 遇 None 直接返回未排序原列表。

**架构推论：** 「队列凑批 + Future 回填」让模型服务吞吐与上游并发解耦，但 0.01 秒窗口是硬编码，无法按负载自适应。

**架构推论：** 「取 max 聚合长文本切片分数」偏向召回（只要一个窗口相关就算相关），但可能放大噪声。

**架构推论：** sigmoid 拉伸 + 0.28 阈值是一套耦合的启发式，换模型后阈值需重新标定。

**架构推论：** 同步/异步 embed 路径对 figure/equation 行的处理不一致，说明「清洗」责任没有统一到一处。

**而有一处主核明显更强：「批处理参数与运行统计要可查、可调」。** PG 有 `pg_settings` 看 `work_mem` / `shared_buffers` 的来源与当前值，有 `pg_stat_statements` 看查询耗时；QAnything 的 batch_size / 0.01s 窗口硬编码在代码里，没有运行时视图能回答「当前队列深度多少、平均 batch 多大、推理耗时多少」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/dependent_server/embedding_server/embedding_async_backend.py` | `EmbeddingAsyncBackend` | ONNX 嵌入推理后端（CPU/GPU 双 provider） |
| `qanything_kernel/dependent_server/embedding_server/embedding_async_backend.py` | `process_queue` | asyncio 队列凑批 + 线程池推理 |
| `qanything_kernel/dependent_server/rerank_server/rerank_async_backend.py` | `RerankAsyncBackend` | ONNX 重排后端（90 行/172 行文件） |
| `qanything_kernel/dependent_server/rerank_server/rerank_async_backend.py` | `tokenize_preproc` | 长文本滑窗 + 切片聚合 |
| `qanything_kernel/dependent_server/rerank_server/rerank_async_backend.py` | `sigmoid` | logits→分数 + 两极拉伸 |
| `qanything_kernel/connector/embedding/embedding_for_online_client.py` | `YouDaoEmbeddings` / `aembed_documents` | 异步批嵌入客户端 |
| `qanything_kernel/connector/rerank/rerank_for_online_client.py` | `YouDaoRerank` / `arerank_documents` | 异步重排客户端 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：embedding_async_backend.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/dependent_server/embedding_server/embedding_async_backend.py)
- [ONNX Runtime 性能调优文档](https://onnxruntime.ai/docs/performance/tune-performance.html)
- [PostgreSQL pg_stat_statements 文档](https://www.postgresql.org/docs/current/pgstatstatements.html)

## 与主核 / AI 的关系

异步批处理队列与主核在「**如何把碎请求合并成高效批次、并让参数可观测**」这个问题上同构——而 PG 用 GUC 参数与统计视图给出了成熟答案。

**「队列凑批」对应 PG 的 WAL 批量刷写与 `commit_delay` / `commit_siblings`。** 都是「等一小会儿把多个请求合成一次 I/O/推理」；PG 的 `commit_delay` 可按负载调整且有 `pg_stat_wal` 统计，QAnything 的 0.01 秒硬编码不可调。

**「Future 回填」对应 PG 的并行查询 `Gather` 节点。** 并行 worker 各算一部分，由 leader 汇总返回；QAnything 的 `set_result(result[start:end])` 是更细粒度的手工汇总，但缺少「哪个 future 对应哪段」的强类型保证（靠顺序切片）。

**「CPU/GPU provider 切换」对应 PG 的 `ALTER SYSTEM SET` 与 `pg_settings.source`。** 配置来源与生效方式在 PG 里可查；QAnything 的 provider 由启动参数 `use_cpu` 决定，运行时不可查。

**「sigmoid 拉伸 + 阈值」对应 PG 的 `EXPLAIN ANALYZE` 的 rows 估算校正。** 都是「对模型输出做工程化后处理以适配下游决策」，但 PG 的估算误差能用 `ANALYZE` 更新统计信息来收敛，QAnything 的 0.28 阈值是静态启发式。

**而有一处主核明显更强：「运行统计要能被查询」。** PG 的 `pg_stat_activity.wait_event_type` 能看当前等待什么、`pg_stat_bgwriter` 能看刷盘统计；QAnything 的队列深度、批大小、推理耗时只散落在 `time_record` 字典里随单次请求返回，**没有系统级视图**。

对 agent 工程最直接的价值有五条。其一，**「碎请求合并成批次」**：agent 调 embedding/rerank 要用队列凑批。其二，**「批次窗口要可调可观测」**：不要硬编码 0.01 秒。其三，**「长文本滑窗取 max」**：重排超长文档要切片聚合。其四，**「后处理阈值要随模型标定」**：换模型后分数阈值要重标。其五，**「同步异步路径要一致清洗」**：避免 figure/equation 行在一条路径漏过滤。
