---
project: typesense
feature: batched-indexing
title: 批量索引管线与字段并行写入
page_type: feature
schema_version: 1
refs:
  - path: include/batched_indexer.h
    symbols: [BatchedIndexer, RAFT_REQ_LOG_PREFIX, enqueue, serialize_state, skip_index, GC_INTERVAL_SECONDS]
  - path: src/batched_indexer.cpp
    symbols: [BatchedIndexer::enqueue, get_collection_name, populate_skip_index, persist_applying_index, serialize_state]
  - path: src/index.cpp
    symbols: [batch_memory_index, index_field_in_memory, validate_and_preprocess, validate_index_in_memory, compute_token_offsets_facets]
  - path: src/collection.cpp
    symbols: [batch_index, batch_index_in_memory, index_in_memory]
  - path: include/index.h
    symbols: [index_record, index_operation_t, Index]
---
## 一句话职责

把「一次 HTTP 导入请求」拆成三步：先把请求分块落到 KV 的 `$RL_` 键下，再按集合名哈希进队列由固定线程消费，最后按字段维度并行建索引 —— 目的是让 Raft 的串行写线程尽快脱身。

## 机制是什么

Typesense 的写入是**三级异步**的，每一级都在为上一级让路。

**第一级是 Raft 日志。** `ReplicationState::on_apply` 拿到已提交的日志条目后，不直接在 Raft 线程里建索引，而是 `batched_indexer->enqueue(request, response)` —— 源码注释写明理由：「为避免阻塞串行 Raft 写线程，先把日志条目持久化到本地存储，真正的操作交给按集合分片的批索引线程」。

**第二级是请求缓冲。** `BatchedIndexer::enqueue` 把请求按分块（chunk）写进 `store` 的 `$RL_<start_ts>_<chunk_seq>` 键。它维护一张 `req_res_map`（`start_ts → req_res_t`），每来一块就 `num_chunks++`；只有当 `req->last_chunk_aggregate` 为真（即这是最后一块）时才把请求号塞进 `queues[queue_id]` 并 `notify_one`。`queue_id` 由集合名哈希决定：`StringUtils::hash_wy(coll_name) % num_threads` —— **同一集合的请求永远落到同一队列**，这是为了保住「同集合写入有序」。

**第三级是索引线程。** `run()` 起 `num_threads` 个线程，每个线程循环：等自己的队列非空 → 弹出请求号 → 从 `req_res_map` 取上下文 → 用 `store->scan(req_key_start_prefix)` 从「上次处理到的分块」开始扫 `$RL_` 前缀 → 逐块把请求 JSON 还原成 `http_req`、调回路由的 handler。处理完 `store->delete_range` 清掉该请求的全部日志、`req_res_map.erase`。

**`index_record` 是批处理的原子单位。** `include/index.h` 里它带 `seq_id`、`doc`/`new_doc`/`old_doc`/`del_doc`、`operation`（`CREATE`/`UPDATE`/`UPSERT`/`EMPLACE`/`DELETE`）、`dirty_values`、`field_index`（字段名 → `offsets_facet_hashes_t`）、`points`（静态排序分）、以及一个 `Option<uint32_t> indexed` 状态位。**它把「这一条文档的索引过程」变成一个带状态的记录**：验证阶段可能把它标记为失败，后续所有阶段都靠 `indexed.ok()` 跳过失败项。

**验证与分词在批的第一遍做，按批切窗口并行。** `Index::batch_memory_index` 把 `iter_batch` 按 `concurrency = 4` 切成等长窗口（`window_size = (size + threads - 1) / threads` 向上取整），每窗口一个 `thread_pool->enqueue` 跑 `validate_and_preprocess`，主线程用 `num_processed == num_queued` 的条件变量等全部完成。这一步做四件事：`validate_index_in_memory`（类型校验与脏值转写）、更新操作算差量（`get_doc_changes` + `scrub_reindex_doc`）、`compute_token_offsets_facets`（分词并算 facet 哈希）、取 `points`（静态排序分）。

**第二遍按字段并行。** 主线程收集本批出现过的所有字段名（`found_fields`，来自每条记录的 `doc.items()`），再**每个字段一个任务** 交给线程池跑 `index_field_in_memory`。这是一个很关键的转置：**不是「每条文档一个任务」，而是「每个字段一个任务」** —— 因为同一字段的倒排树只有一个，按字段并行才不会有写冲突，而不同字段之间天然独立。

**`index_field_in_memory` 按字段类型走不同的写入路径。** `id` 字段只做 `seq_ids->upsert`；非字符串字段走 `iterate_and_index_numerical_field`（一个模板函数，遍历批里每条有该字段的记录、调传入的 lambda —— int32/int64/float/bool/geo/数值数组各自一个 lambda）；字符串与「非字符串的 facet 字段」走同一条路径：先把整批的 `token → [(seq_id, points, offsets)]` 聚合起来，再对每个 token 一次 `art_inserts`。

**字符串字段的批聚合是这一层的核心优化。** 它先建 `std::unordered_map<std::string, std::vector<art_document>> token_to_doc_offsets`，遍历批里每条文档、把该字段已算好的 `token → offsets` 全部塞进去，同时跟踪 `max_score`（本批在该字段上的最大 points）；然后对每个 token 只调一次 `art_inserts`。这让「1000 条文档共享 500 个词」变成 500 次树插入而不是 1000×平均词数 次，也顺带把 `max_score` 的正确性交给 ART 的批量插入路径处理。

**facet 索引在这里一并写入。** 同一条路径里若字段是 facet，就把 `facet_hash_values_t`（长度 + 哈希数组）按 `seq_id % ARRAY_FACET_DIM` 塞进 `facet_index_v3[字段][片]`；若字段是 `infix`，还把每个 token 的 `hash_wy` 取模 4 塞进 `infix_index[字段][片]`。这两个写入都发生在字段循环里，与倒排插入同一遍。

## 怎么实现的

**`enqueue` 的关键细节是「先落盘、后入队」。** 每块都 `store->insert(request_chunk_key, req->to_json())`；只有最后一块才 `queued_writes += (chunk_sequence + 1)` 并把请求号入队。源码注释还标了后续禁读 `req` 变量的一条纪律：「此后必须不再读 `req` 的变量（除 `_req`），以防与索引线程发生数据竞争」。

**对老版本请求有一处串行兜底。** `is_old_serialized_request = (req->start_ts == 0)` —— 表示这是 v0.21 及以前不支持批处理的序列化请求。这种请求无法区分彼此，只能串行：入队后 `while(true)` 轮询 `req_res_map.empty()` 才返回。

**流式输入靠 `proceed_req` 推进。** 若 `read_more_input` 为真（`req->_req->proceed_req`），就构造一个 `deferred_req_res_t` 并给消息分发器发 `REQUEST_PROCEED_MESSAGE`，让 HTTP 层继续读下一块。

**崩溃恢复有一条很聪明的捷径。** `BatchedIndexer` 维护 `skip_index`（默认 `UNSET_SKIP_INDEX = -9999`）与 `SKIP_INDICES_PREFIX = "$XP"`。`persist_applying_index()` 把当前正在处理的 `write_log_index` 写进 meta store；启动时 `populate_skip_index()` 从 `$XP` 前缀读回第一个值作为 `skip_index`。处理日志时若 `write_log_index == skip_index`，就打一条「这条写日志上次似乎触发过崩溃，跳过」并 `populate_skip_index()` 取下一条。**这等于用「上次崩在哪」当作跳过清单**，代价是那条请求被静默丢弃。

**GC 只清「不完整且超时」的请求。** `run()` 的主循环每秒醒一次，`GC_INTERVAL_SECONDS = 60` 秒做一次 GC：遍历 `req_res_map`，对 `!is_complete` 且距 `last_updated` 超过 `GC_PRUNE_MAX_SECONDS = 3600` 秒的请求做清理（删日志键 + 从 map 移除）。

**快照要序列化「处理到哪了」。** `serialize_state` 把 `queued_writes` 与整张 `req_res_map`（每项的 `start_ts`、`num_chunks`、`next_chunk_index`、`is_complete`、请求 JSON、`prev_req_body`）写成 JSON 存进 `BATCHED_INDEXER_STATE_KEY = "$BI"`；`load_state` 反向还原并把未完成的请求重新入队。注释写明 `serialize_state` 要求外部同步（`on_snapshot_save` 里先拿 `pause_mutex` 的独占锁）。

**回写盘发生在内存索引之后。** `Collection::batch_index` 先 `batch_index_in_memory`（纯内存），再逐条写盘：新文档用一个 `WriteBatch` 同时写 `$DI` 映射与 `$SI` 正文；更新文档只写 `$SI`。写盘失败时调 `remove_document` + 重新 `index_in_memory(old_doc)` 回滚内存，并把记录标成 500。返回值里 `json_out[record.position]` 被替换成 `{"success":..., "document":..., "error":..., "code":...}` —— **逐条的成败是分别回报的**，一次 import 里可以有部分成功。

## 关键取舍

**源码事实：** `batch_memory_index` 的 `concurrency` 是硬编码的 `const size_t concurrency = 4`，不读配置；而它构造 `num_threads = std::min(concurrency, iter_batch.size())`，所以小批（少于 4 条）会自动减少线程。**源码事实：** 第一遍并行只覆盖 `validate_and_preprocess`，第二遍按字段并行的任务数等于「本批出现过的字段数」，两遍之间用条件变量做完整屏障，没有流水线重叠。**源码事实：** `queue_id` 由集合名哈希取模决定，`get_collection_name` 对 `post_create_collection` 路由会从 body 里解析 `name`，注释说明理由是「保证建集合与写该集合落到同一队列」。**源码事实：** `write_log_index` 是 `thread_local`（`thread_local_vars.cpp` 只有 7 行），崩溃时的「最后处理到哪」靠它 + `$XP` 键共同恢复。**源码事实：** `skip_index` 的跳过是静默的 —— 只打 `LOG(ERROR)`，然后 `populate_skip_index()` 取下一个跳过号，不重试也不回报客户端。

**架构推论：** 三级异步把「日志提交」与「索引生效」彻底解耦：客户端拿到的是「已提交进 Raft」而不是「已可检索」。这是可用性优先的必然结果（`DESIGN.md` 明写「宁可返回稍旧的结果，也不要不可用」），但代价是**读己之写不成立**，除非调用方等 `queued_writes` 归零。

**架构推论：** 按字段并行而不是按文档并行，是这套设计的精华。按文档并行会让多条线程同时改同一棵 ART 树与同一张 facet 表，必须加锁；按字段并行则天然无冲突，代价是**单个超大字段（比如只有一个正文域）无法并行** —— 这是「按维度分片」的固有上限。

**架构推论：** 字符串字段的「先聚合 token 再批量插树」把 N×M 次插入压成 M 次，这是索引吞吐的最大来源。它同时解释了为什么 `ART` 要有 `art_inserts`（多文档一次插入）这个 API —— 索引模型与批处理模型是配套设计的。

**架构推论：** 崩溃恢复用「跳过上次崩的那条」而不是「重放并去重」，是一条非常务实的取舍：它保证进程能起来，代价是**该条写入被丢掉且客户端可能已经收到成功**。这也解释了为什么 `queued_writes` 要做成计数器并序列化进快照 —— 恢复后要能回答「还有多少写在路上」。

**而有一处主核明显更强：写入的原子性与可见性边界。** 主核 `engine/db/` 的一次写入有明确的 xid、落在同一个 WAL 里、提交点由日志定义，读者看到的要么全是要么全不是；这里的批索引是「逐条成功/逐条失败」，内存索引可能已经生效而磁盘写失败后又被回滚，中间窗口里读者能看到不一致的状态。主核还有 `txn/vacuum.c` 决定旧版本何时可回收，而这里的内存索引与磁盘文档没有任何版本对账机制。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/batched_indexer.h` | `BatchedIndexer` | 请求缓冲 + 队列 + 工作线程 + 崩溃跳过清单 |
| `include/batched_indexer.h` | `RAFT_REQ_LOG_PREFIX` | `$RL_` 前缀，请求分块在 KV 里的落点 |
| `include/batched_indexer.h` | `enqueue` | 落盘分块、最后一块才入队 |
| `include/batched_indexer.h` | `skip_index` | 上次崩溃时正在处理的日志号，启动时从 `$XP` 读回 |
| `include/batched_indexer.h` | `GC_INTERVAL_SECONDS` | 60 秒一次的未完成请求清理 |
| `include/batched_indexer.h` | `serialize_state` | 把在途请求写进快照状态 |
| `src/batched_indexer.cpp` | `BatchedIndexer::enqueue` | 分块键 = `$RL_<start_ts>_<chunk_seq>` |
| `src/batched_indexer.cpp` | `get_collection_name` | 按集合名哈希定队列，建集合与写集合同队列 |
| `src/batched_indexer.cpp` | `persist_applying_index` | 把当前日志号写进 `$XP` |
| `src/batched_indexer.cpp` | `populate_skip_index` | 从 `$XP` 前缀读回跳过号 |
| `src/index.cpp` | `batch_memory_index` | 两遍处理：4 窗口并行验证 → 按字段并行写入 |
| `src/index.cpp` | `validate_and_preprocess` | 校验 + 差量 + 分词 + 取静态分 |
| `src/index.cpp` | `validate_index_in_memory` | 类型校验与脏值转写，按字段类型分支 |
| `src/index.cpp` | `index_field_in_memory` | 按字段类型写入倒排/数值/分面/geo 索引 |
| `src/index.cpp` | `compute_token_offsets_facets` | 分词并算 facet 哈希，结果存在 `index_record` 里 |
| `src/collection.cpp` | `batch_index` | 先内存后写盘，写盘失败回滚内存 |
| `src/collection.cpp` | `batch_index_in_memory` / `index_in_memory` | 批/单条的纯内存索引入口 |
| `include/index.h` | `index_record` | 一条文档的索引状态载体（含 `field_index`、`points`） |
| `include/index.h` | `index_operation_t` | `CREATE`/`UPDATE`/`UPSERT`/`EMPLACE`/`DELETE` |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [Typesense 批量导入文档](https://typesense.org/docs/latest/api/documents.html)
- [braft：基于 brpc 的 Raft 实现](https://github.com/baidu/braft)
- [RocksDB WriteBatch](https://github.com/facebook/rocksdb/wiki/Basic-Operations)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的写入是「事务内一条一条（或一批）提交，提交即可见」；Typesense 的写入是「提交即持久、索引异步生效」。两条路线的差别不在性能，而在**对外承诺的语义**。

**其一，三级异步的代价要显式暴露。** 客户端拿到 200 只代表「已进 Raft」，不代表「已可检索」。对 agent 的启示：**异步写入的系统必须提供「追上进度」的查询入口**（这里是 `queued_writes`），否则调用方无法判断何时能读到自己的写。

**其二，按维度并行而不是按行并行。** 按字段分片让同一棵树的写天然串行。对 agent 的启示：**索引构建的并行度应该由「数据结构的分片边界」决定，而不是由「数据条数」决定**；前者无锁、后者处处要锁。

**其三，批聚合压平插入次数。** 同一批内先按 token 聚合再插树，把 N×M 次压成 M 次。对 agent 的启示：**批量写入的收益主要来自「按目标结构的键聚合」**，而不是简单地把循环放线程池里。

**其四，崩溃恢复的「跳过」是负债。** `skip_index` 让进程能起来，但那条请求被静默丢弃。对 agent 的启示：**恢复策略必须在「能启动」与「不丢数据」之间明确选一个，并把选择写进文档**；静默跳过是最危险的默认值，因为它的症状只在数据缺失时才显现。

**其五，逐条成败比整体成败更有用。** `batch_index` 对每条文档回写 `success`/`error`/`code`。对 agent 的启示：**批量操作的返回必须是逐条结果**，否则调用方无法重试失败项，只能整批重来 —— 而整批重来会重复已成功的写入。
