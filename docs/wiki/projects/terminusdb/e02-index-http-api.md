---
project: terminusdb
feature: index-http-api
title: 增量索引与 HTTP 请求调度
page_type: feature
schema_version: 1
refs:
  - path: src/server/routes.pl
    symbols: [document_handler, db_handler, authenticate, api_report_errors]
  - path: src/server/routes/request_worker_pool.pl
    symbols: [dispatch_request, worker_pool_stats, worker_busy_stats]
  - path: src/core/api/api_indexer.pl
    symbols: [api_indexable, indexer_process_commit, schema_store_indices]
---
## 一句话职责

`routes.pl` 把 HTTP 请求分派到文档/数据库处理器，`request_worker_pool.pl` 用固定 worker 池与看门狗承载请求，`api_indexer.pl` 则从每次提交的层差量里提取变更文档供向量索引消费。

## 机制是什么

`src/server/routes.pl`（5037 行）的模块注释自称「Terminus DB API interface / A RESTful endpoint inventory」，导出 `document_handler/5`、`db_handler/5,6`、`authenticate/3`、`cors_handler/3,4`、`api_report_errors/3`。所有业务能力最终都挂到这张路由表上，而 `src/server/routes/request_worker_pool.pl` 负责承载并发。

worker 池的注释写得很清楚：「The pool uses a message queue per worker. Requests are round-robin distributed. Each worker thread runs worker_loop/1, which blocks on its message queue waiting for work.」线程以 `detached(false)` 创建，目的是让线程死亡可通过 `thread_property/2` 观察——注释直言「A dead worker is a fatal condition that must crash the server, not silently degrade」。看门狗在每个请求后收 `ready` 信号；若分配了工作却在宽限期内没收到 `ready`，就检查线程是否死亡或卡住，任一情况都 `halt(1)` 崩溃而非静默降级。宽限期默认 300 秒，可由 `TERMINUSDB_WORKER_WATCHDOG_GRACE` 覆盖，且注释强调它不是请求超时、不杀忙碌线程——**只把「线程已死」当致命，「跑得久」只记警告**。

客户端断连通过管道取消传递：Rust 调用 `cancel_pipe_request/1`，`active_pipe/3` 把输出 fd 映射到 worker 线程，随后给线程发 `error(client_disconnected, _)`，让它「at the next goal boundary (e.g. between id_triple calls in WOQL)」中止——这是协作式取消，不是强杀。

索引侧的关键优化在 `src/core/api/api_indexer.pl`：`api_indexable/5` 的注释明确说它用 Rust 的 `$changes:collect_changed_documents_filtered/5`，「operates directly on the layer's triple additions/removals and is orders of magnitude faster than the Prolog commits_changed_id/5」。首个提交没有 diff，就退化为 `ask(Commit_Descriptor, t(Id, rdf:type, Type))` 全量扫描并把所有文档标为 `Inserted`。`change_type_to_op/3` 把 Rust 的 `added`/`changed`/`deleted` 原子映射成 `json{op:'Inserted'|'Changed'|'Deleted', id:Id}`。

Rust 侧 `src/rust/terminusdb-community/src/changes.rs` 的 `changed_document_ids/2` 展示了差量算法：Phase 1 遍历 `instance.triple_additions()` / `triple_removals()`，按 `rdf:type` Delta 分类出 Added/Deleted/Changed；Phase 2 把结果分成文档类型与非文档类型，跳过非文档的 Added/Deleted（父文档已有自己的条目）；Phase 3 对非文档 Changed 沿 `instance.triples_o(current)` 向父节点走，直到找到文档类型并标为 Changed。注释点明跳过 HashMap 迭代可避免非确定性结果。

## 怎么实现的

**路由与认证。** `routes.pl` 把 `document_handler/5`、`db_handler/5,6` 注册到 HTTP 分派表，`authenticate/3` 做鉴权，`api_report_errors/3` 统一把异常翻译为 HTTP 错误响应，`cors_handler/3,4` 处理跨域头。业务处理器最终调用 `core/api` 下的 `api_woql`、`api_document`、`api_changes` 等模块。

**worker 池初始化与分派。** `init_request_worker_pool/1` 对 `between(1, Workers, I)` 每个编号 `message_queue_create(Queue)` 并 `atom_concat(worker_, I, Alias)`，线程以 `detached(false)` 创建以便 `thread_property/2` 观察死亡。`dispatch_request/5,6,7` 按 round-robin 把请求放进 worker 队列并记录 `worker_busy(Alias, DispatchTime)`；每个请求结束 worker 给 watchdog 队列发 `ready`，watchdog 清除 busy 标记。

**看门狗与取消。** `worker_busy_stats/1` 用 `get_time(Now)` 减 DispatchTime 算每个忙碌 worker 的 `dispatch_time_seconds`。`watchdog_grace_period/1` 读 `TERMINUSDB_WORKER_WATCHDOG_GRACE`，正整数为秒数，`0`/`false` 关闭警告，默认 300；注释强调只在线程死亡时 `halt(1)`。客户端断开时 `cancel_pipe_request/1` 通过 `active_pipe(OutputWriteFd, ThreadId, Alias)` 找到目标线程，发 `error(client_disconnected, _)` 让其在下一个目标边界中止。

**索引差量。** `api_indexable/5` 对有前一个提交的分支调 Rust 谓词取变更 id 与 ChangeType，`change_type_to_op/3` 映射为 Inserted/Changed/Deleted；无前一提交则 `ask(Commit_Descriptor, t(Id, rdf:type, Type))` 全量扫描。`api_index_jobs/8` 用 `embedding_type_queries` 取每个类型的嵌入查询，`all_class_frames` 取类帧，构造 embedding context 后 `commit_ops_begin` 并逐 `commit_op` 写出操作。`schema_store_indices/2` 从 schema 里读索引声明，`indexer_process_commit/4` 推进索引器到指定提交。

## 关键取舍

**源码事实：** `request_worker_pool.pl` 注释写「A dead worker is a fatal condition that must crash the server, not silently degrade」；`watchdog_grace_period/1` 默认 300 且「NOT a request timeout」；`api_indexable/5` 调用 `'$changes':collect_changed_documents_filtered(Transaction, [TypeAtom], Id, ChangeType)`；`change_type_to_op(added, Id, json{op:'Inserted', id:Id})`；`changes.rs` 的 Phase 2 注释说明跳过非文档 Added/Deleted 是为了避免 HashMap 迭代顺序导致的非确定性。

**架构推论：** 「worker 死亡即崩溃」把静默降级变成可观测故障，代价是牺牲可用性换确定性。

**架构推论：** 「协作式取消在目标边界生效」让长查询可中断而不破坏内部状态，代价是不保证即时停止。

**架构推论：** 「索引差量用 Rust 跑」把热门路径从 Prolog 枚举换成原生层扫描，语义不变而性能提升。

**架构推论：** 「跳过冗余的非文档变更」用父文档已存在这一不变量消除重复上报，但依赖该不变量始终成立。

而有一处主核明显更强：**主核 `engine/db/` 的 WAL 与复制槽是持久化的**，`pg_stat_replication` 可查每个下游的 LSN 进度、断连后可从 LSN 续传；TerminusDB 的索引刷新靠 `api_indexable/5` 在提交间算差量，索引器进度记录在外部注册服务里，源码注释说 Rust IndexerRegistry 处理 `/last-indexed`、`/push`、`/check`——没有主核那种内建、事务一致的复制进度目录。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/server/routes.pl` | `document_handler` / `db_handler` | 文档与数据库 HTTP 路由 |
| `src/server/routes.pl` | `authenticate` / `api_report_errors` | 认证与错误响应 |
| `src/server/routes/request_worker_pool.pl` | `dispatch_request` / `worker_pool_stats` | 请求分派与池状态 |
| `src/server/routes/request_worker_pool.pl` | `worker_busy_stats` | 忙碌worker与耗时统计 |
| `src/core/api/api_indexer.pl` | `api_indexable` / `indexer_process_commit` | 提交差量枚举与索引处理 |
| `src/core/api/api_indexer.pl` | `schema_store_indices` | schema 中的索引声明读取 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [TerminusDB HTTP API 文档](https://terminusdb.com/docs/api)
- [PostgreSQL 复制监控文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的复制槽与连接池，索引与 HTTP 调度给 agent 工程的启示有五条。

其一，**静默降级比崩溃更危险**。worker 死亡即 halt，agent 的执行器也应显式暴露失效而非继续假装可用。

其二，**长任务用协作式取消**。在目标边界检查断开信号，agent 的长工具调用也可分段检查取消标志。

其三，**热路径下沉到原生实现**。`api_indexable` 走 Rust 层扫描，agent 的高频聚合也应识别热点并优化，而不是全量重算。

其四，**差量上报要消除冗余**。跳过非文档 Added/Deleted，agent 的事件上报也应避免同一变更从多条路径重复触发。

其五，**进度要可查询且事务一致**。主核的 LSN 可从 SQL 查看，agent 的任务游标也应持久化并对调用方可见。
