---
project: typesense
feature: raft-replication
title: 单主 Raft 复制与快照
page_type: feature
schema_version: 1
refs:
  - path: include/raft_server.h
    symbols: [ReplicationState, ReplicationClosure, cached_disk_stat_t, on_apply, on_snapshot_save, leader_term, is_read_caught_up, refresh_nodes]
  - path: src/raft_server.cpp
    symbols: [ReplicationState::write, on_apply, save_snapshot, on_snapshot_load, write_to_leader, do_dummy_write, refresh_catchup_status]
  - path: include/store.h
    symbols: [get_updates_since, create_check_point, get_latest_seq_number, reload]
  - path: include/batched_indexer.h
    symbols: [serialize_state, load_state, pause_mutex]
---
## 一句话职责

用 braft（百度 Raft 实现）把每个写请求变成一条复制日志，让主节点串行分配顺序、从节点转发或重放，并用 RocksDB checkpoint 生成可下发的一致性快照。

## 机制是什么

Typesense 的集群是「单主 + N 只读/可转发从节点」。`ReplicationState` 继承 `braft::StateMachine`，是整个复制层的唯一入口。

**写请求一律先变成日志。** `ReplicationState::write` 的流程是：检查 `shutting_down`、检查磁盘剩余空间（`cached_disk_stat_t::has_enough_space`，用 `statvfs` 且 30 秒内复用结果）、取 `node_mutex` 共享锁；若本节点不是 leader 就 `write_to_leader` 转发（把请求原样代理给 leader 的 API 端口，支持 POST/PUT/DELETE/PATCH，import 类请求走异步代理）；若是 leader，就把 `request->to_json()` 塞进 `braft::Task`，`task.done = new ReplicationClosure(request, response)`，`task.expected_term = leader_term.load()`（注释「避免 ABA 问题」），再 `node->apply(task)`。**注意：write 里不做任何索引动作** —— 源码注释明确「实际写入只能在 `on_apply` 里做，以保证一致性」。

**真正的应用在 `on_apply`。** braft 在日志提交后回调 `on_apply(braft::Iterator&)`，它遍历已提交的条目：用 `braft::AsyncClosureGuard` 托管 `iter.done()`（避免回调阻塞主线程），从 `ReplicationClosure` 取回原始的 `http_req`/`http_res`；若 `iter.done()` 为空（说明这是从节点重放、没有本地 closure），就 `request_generated->load_from_json(iter.data().to_string())` 从日志体还原请求。然后记下 `request_generated->log_index = iter.index()`，调 `batched_indexer->enqueue(...)` —— **on_apply 只负责把请求丢进批索引队列，不做索引**。若是本地产生的写入（`iter.done()` 非空），还要 `pending_writes--`。

**`ReplicationClosure` 是刻意空的。** 它继承 `braft::Closure`，`Run()` 里只有一句 `std::unique_ptr<ReplicationClosure> self_guard(this);`，注释说明「不需要做什么，回复客户端由上游处理」。这是「日志提交」与「请求完成」解耦的关键：客户端看到的是 `on_apply` 之后 batched_indexer 处理完再回的响应，closure 只负责自删。

**快照是两层结构。** braft 的 `on_snapshot_save` 提供 `SnapshotWriter`，但 `ReplicationState` 不逐个文件往里写，而是先做一次 RocksDB Checkpoint：拿 `batched_indexer->get_pause_mutex()` 的独占锁（让批索引停在一个干净点），把 `batched_indexer->serialize_state(...)` 的结果写进 `BATCHED_INDEXER_STATE_KEY`，`clear_skip_indices()` 清掉跳过清单并 flush meta 库，然后 `store->create_check_point(&checkpoint, db_snapshot_path)`。之后在 `save_snapshot` 这个 bthread 里把 checkpoint 目录里的每个文件 `writer->add_file(db_snapshot_name + "/" + 文件名)` 登记。**「暂停批索引 → 序列化在途状态 → Checkpoint」这三步必须按序**，因为 checkpoint 只保证 RocksDB 内部一致，不保证「内存里的批索引状态」与它一致。

**装快照是「整库替换」。** `on_snapshot_load` 先 `CHECK(!node || !node->is_leader())`（leader 不该装快照），把 `read_caught_up` 与 `write_caught_up` 都置 false（此时读写都必须被拒），然后 `store->reload(true, snapshot_path + "/db_snapshot")` —— 清空 state 目录、把快照拷进来、重开库，最后 `init_db()` 重新加载所有集合。

**快照后必须补一条空写。** `save_snapshot` 结尾调 `do_dummy_write()`，注释写明理由：「快照不能在上次快照之后没有任何写入时被触发；快照后立刻做一次空写，确保这种情况永远不会发生」。实现是向 leader 的 `/health` 发一个空 POST。

**从节点转发带流式特例。** `write_to_leader` 里若 `request->_req->proceed_req && response->proxied_stream` 就直接 `request->notify()` 返回（流式请求的中继控制权交回调用方）；否则按 HTTP 方法分别调 `HttpClient::post_response` / `put_response` / `delete_response` / `patch_response`；POST 里若路径以 `import` 开头就走 `post_response_async`（导入是异步流式响应）。

**健康度由两级延迟共同决定。** `refresh_catchup_status` 读 `node->get_status()`，用 `apply_lag = last_index - current_index`（`current_index` 在 `applying_index == 0` 时退化成 `known_applied_index`，源码注释指向 braft 的一个已知问题）与 `batched_indexer->get_queued_writes()` 两个量，分别与 `healthy_read_lag`（默认 1000）与 `healthy_write_lag`（默认 500）比较，得出 `read_caught_up` 与 `write_caught_up` 两个布尔。

## 怎么实现的

**启动顺序有三条分支。** `start()` 先解析节点配置（`to_nodes_config` 把单个 endpoint 拼成 `ip:port:api_port`，多节点走 `resolve_node_hosts` 逐项做 `hostname2ip`），然后设四个 braft flag：`raft_do_snapshot_min_index_gap = 1`、`raft_max_parallel_append_entries_rpc_num = 1`、`raft_enable_append_entries_cache = false`、`raft_max_append_entries_cache_size = 8`、`raft_max_byte_count_per_rpc = 4MB`。接着看 `raft_dir/snapshot` 是否有内容：有就什么都不做、等 `on_snapshot_load` 来初始化 DB；没有就 `store->reload(true, "")` 清库重来再 `init_db()`。最后 `new braft::Node("default_group", PeerId(peering_endpoint, api_port))` 并 `init`。

**节点标识用 API 端口而不是 raft 端口。** `braft::PeerId(peering_endpoint, api_port)` 把 `api_port` 当 PeerId 的第二个字段，`get_leader_url_path` 也从 `leader_addr`（`ip:raft_port:api_port`）里取第三段当 HTTP 端口。这样「谁是 leader」与「往哪个 HTTP 端口转发」用的是同一份配置。

**`refresh_nodes` 支持在线改配置。** 它拿 `node_mutex` 共享锁、`node->refresh_conf` 或等价操作更新 peer 列表，失败打日志。配上 `trigger_vote`（主动触发一次选举）与 `is_alive`、`node_state`，构成运维面。

**关停是优雅的。** `shutdown()` 先置 `shutting_down = true`（此后 `write` 一律 503），然后**轮询 `pending_writes` 归零**（每秒打一次日志），再 `node->shutdown(nullptr)` 与 `node->join()`。这个「等在途写完」的顺序不能反：先 join 会让 `on_apply` 的 `pending_writes--` 发生在关停之后。

**磁盘水位是一道写入门槛。** `cached_disk_stat_t::has_enough_space` 用 `statvfs` 取总块数与可用块数，算使用率百分比，与 `config->get_disk_used_max_percentage()` 比较；结果缓存 30 秒（`REFRESH_INTERVAL_SECS`）。超限时 `write` 直接返回 500「拒绝写入：磁盘空间将耗尽」。

**`read()` 是空的。** 源码里 `ReplicationState::read` 只有一行注释：「未使用：为一致性可以拒绝 follower 的读，目前我们没有用 raft 实现读」。这说明读路径完全绕过 Raft —— follower 的读可能是陈旧的，这与 `DESIGN.md` 的「可用性优于一致性」一致。

## 关键取舍

**源码事实：** `write` 里对 `expected_term` 的使用带着「避免 ABA」的注释，但该字段只在 `node->apply(task)` 时校验一次；没看到任何重试逻辑，term 不匹配时的失败路径由 braft 内部处理。**源码事实：** `on_snapshot_save` 里对 `pause_mutex` 取的是独占锁，而 `BatchedIndexer` 的索引线程在处理每块时取的是共享锁 —— 也就是说快照会**阻塞所有索引线程**，直到 checkpoint 建好。**源码事实：** `do_dummy_write` 发的是 `/health` 的 POST，即「用健康检查端点充当写探针」；它不区分该请求是否真的产生了日志。**源码事实：** `refresh_catchup_status` 里 `healthy_read_lag` 与 `healthy_write_lag` 的默认值在 `config.h` 里分别是 1000 与 500，而 `healthy-write-lag` 从配置文件读时的默认值写的是 100 —— 两处默认值不一致。**源码事实：** `read()` 是空实现，follower 的读完全不做一致性检查，只有 `read_caught_up` 这个标志供上层自行判断。

**架构推论：** 「write 只写日志、on_apply 只入队、batched_indexer 才建索引」这条三段式是可用性的直接来源：日志提交是毫秒级，索引是秒级，中间用队列吸收尖峰。代价是**「提交成功」与「可检索」之间有一段不确定的延迟**，且这段延迟由 `queued_writes` 与 `apply_lag` 两个量共同决定。

**架构推论：** 快照用「暂停 + 序列化在途状态 + Checkpoint」三步，而不是「遍历内存导出」。这让快照成本与数据量脱钩（checkpoint 是硬链接级），但**暂停窗口的存在意味着快照会带来一次写停顿**；在超大集合上这个停顿可能到秒级。

**架构推论：** 选 braft 而不是自研 Raft，把选举、日志复制、成员变更全部外包。代价是**版本行为与上游绑定** —— `refresh_catchup_status` 里那段「`applying_index == 0` 时退化成 `known_applied_index`」的注释直接引用了一个 braft issue，说明运维语义已被上游实现细节污染。

**架构推论：** 「读不走 Raft」是一条明确的一致性取舍。它换来读的线性扩展（任意 follower 都能答），代价是读可能看不到最新写入。`read_caught_up` 这个标志把判断权交给上层 —— 谁想强一致，谁就得自己检查它。

**而有一处主核明显更强：事务与复制的统一抽象。** 主核 `engine/db/` 的 WAL 同时承担「本地恢复」与「复制单位」两个角色，日志序（LSN）是数据库自己的概念，因此「提交点」与「复制点」是同一个东西；这里的复制单位是 braft 的日志条目、本地恢复单位是 RocksDB 的 WAL，两者是两套编号、两套过期策略，`get_updates_since` 那条路径实际上很少被主流程用到（主流程用的是 braft 自己的日志）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/raft_server.h` | `ReplicationState` | 复制层唯一入口，继承 `braft::StateMachine` |
| `include/raft_server.h` | `ReplicationClosure` | 空实现的 closure，只负责自删 |
| `include/raft_server.h` | `cached_disk_stat_t` | 磁盘水位检查，结果缓存 30 秒 |
| `include/raft_server.h` | `leader_term` | 当前任期，写任务带上它避免 ABA |
| `include/raft_server.h` | `on_apply` / `on_snapshot_save` | braft 的两个核心回调 |
| `include/raft_server.h` | `is_read_caught_up` / `refresh_nodes` | 健康度读取与在线改配置 |
| `src/raft_server.cpp` | `ReplicationState::write` | 非主转发、是主则 `node->apply(task)` |
| `src/raft_server.cpp` | `write_to_leader` | 按 HTTP 方法代理，import 走异步 |
| `src/raft_server.cpp` | `on_apply` | 只入队，不做索引 |
| `src/raft_server.cpp` | `save_snapshot` | 逐文件登记 checkpoint，末尾补一条 dummy 写 |
| `src/raft_server.cpp` | `on_snapshot_load` | `store->reload(true, 快照路径)` 整库替换 |
| `src/raft_server.cpp` | `do_dummy_write` | 向 leader 的 `/health` 发空 POST |
| `src/raft_server.cpp` | `refresh_catchup_status` | `apply_lag` + `queued_writes` 双阈值判健康 |
| `include/store.h` | `create_check_point` | 快照的存储侧实现 |
| `include/store.h` | `reload` | 清目录 / 拷快照 / 重开库 |
| `include/store.h` | `get_latest_seq_number` | 关停时打印的存储序号 |
| `include/batched_indexer.h` | `serialize_state` / `load_state` | 在途请求的序列化与还原 |
| `include/batched_indexer.h` | `pause_mutex` | 快照时独占、索引时共享的读写锁 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [braft：百度开源的 Raft 实现](https://github.com/baidu/braft)
- [brpc：百度开源的 RPC 框架](https://github.com/apache/brpc)
- [Raft 论文：In Search of an Understandable Consensus Algorithm](https://raft.github.io/raft.pdf)
- [RocksDB Checkpoints](https://github.com/facebook/rocksdb/wiki/Checkpoints)

## 与主核 / AI 的关系

主核 `engine/db/` 的复制与恢复共用一套 WAL；Typesense 把「复制」交给 braft、「本地持久化」交给 RocksDB，两套日志各自演进。这是一条「优先复用成熟组件」的路线，与主核「自持全栈」的路线正好相反。

**其一，提交与可见必须分开说。** 这里的 200 只代表「进了 Raft」，不代表「可检索」。对 agent 的启示：**任何异步索引的系统都要把「写入被接受」与「写入生效」当作两个不同的承诺**，并在 API 上分别暴露（例如提供「等到可见」的查询参数）。

**其二，快照的暂停窗口是必须付出的。** 拿 `pause_mutex` 独占 → 序列化 → checkpoint，三步走完才能放开。对 agent 的启示：**做一致快照时必须先让后台任务停在一个可解释的点**，否则会拿到「一半旧一半新」的状态。

**其三，空写续命是一类通用补丁。** 快照后必须补一条 dummy 写，否则下一次快照触发不了。对 agent 的启示：**凡是「有变化才触发」的机制，都要检查「永不变化」这个边界** —— 定时器、检查点、增量同步都会撞上它。

**其四，健康度要含队列长度。** `apply_lag` 只反映 Raft 层的落后，`queued_writes` 才反映应用层的堆积，两个一起看才能判断「能不能读」。对 agent 的启示：**监控一个异步流水线，不能只看第一段延迟**，要端到端把每段的积压都暴露出来。

**其五，读路径绕过复制是可用性选择。** follower 的读可能陈旧，但永远能答。对 agent 的启示：**把「陈旧读」做成显式可选的能力，而不是默认行为**；默认强一致、按需放宽，比反过来安全。
