---
project: typesense
feature: rocksdb-store
title: RocksDB 存储封装与键布局
page_type: feature
schema_version: 1
refs:
  - path: include/store.h
    symbols: [Store, UInt64AddOperator, StoreStatus, batch_write, get_updates_since, create_check_point, reload, scan_fill, delete_range, WAL_ttl_seconds, disableWAL]
  - path: src/collection.cpp
    symbols: [get_seq_id_key, get_doc_id_key, get_seq_id_collection_prefix, batch_index]
  - path: include/collection.h
    symbols: [COLLECTION_META_PREFIX, SEQ_ID_PREFIX, DOC_ID_PREFIX, COLLECTION_NEXT_SEQ_PREFIX, COLLECTION_OVERRIDE_PREFIX]
---
## 一句话职责

把整个进程对 RocksDB 的依赖压缩成一个 `Store` 类，并用一套前缀约定把「文档、id 映射、集合元数据、覆盖规则、请求日志、自增计数器」六类数据塞进同一个 KV 空间。

## 机制是什么

Typesense 的磁盘只有一个 KV 引擎：RocksDB。`Store` 是唯一封装，它在构造函数里定死参数、在析构里关库，对外只暴露十余个方法，每个方法都用 `std::shared_lock` 保护 —— 只有 `close()` 与 `reload()` 用 `std::unique_lock`。头注释把这条并发约定写得很清楚：「锁只用于保护 DB 句柄的赋值，其他操作 RocksDB 自己线程安全，所以读操作用共享锁」。

**连接参数是硬编码的。** `options.IncreaseParallelism()`、`options.OptimizeLevelStyleCompaction()`、`create_if_missing = true`、`write_buffer_size = 4*1048576`、`max_write_buffer_number = 2`、`compression = kSnappyCompression`，并重置了一个 `UInt64AddOperator` 作为 merge operator。WAL 不是默认开：构造函数第三个参数 `disable_wal = true`，注释说明「主库写入不用 WAL，因为 Raft 自己有一套；副本才用 RocksDB 原生 WAL」。调用点也确实是两种：`typesense_server_utils.cpp` 里主库 `Store store(db_dir)`（默认禁 WAL）、meta 库 `Store meta_store(meta_dir, 24*60*60, 1024, false)`（显式开 WAL）。

**`UInt64AddOperator` 是自增计数器的基础设施。** 它是 `rocksdb::AssociativeMergeOperator` 的实现，`Merge` 把已有值与新值各自 `deserialize_uint32_t` 后相加再 `serialize_uint32_t` 写回。这让 `increment(key, 1)` 变成一次 `db->Merge` —— 不需要读-改-写，RocksDB 在 compaction 时把多个 merge 折叠。全仓只有两处用它：集合的 `next_seq_id`（`store->increment(get_next_seq_id_key(name), 1)`）与认证模块的 API Key 自增 ID。注意 merge operator 名字叫 `UInt64AddOperator` 但内部用的是 32 位序列化，名字与实际宽度不一致。

**键的命名有三层结构。** 第一层是两三字节的类型前缀：集合元数据 `$CM`、下一个 seq_id `$CS`、覆盖规则 `$CO`、文档 `$SI`（seq_id 键）、用户 id 映射 `$DI`、批量索引请求日志 `$RL_`、批量索引器状态 `$BI`、跳过索引 `$XP`。注释解释了 `$` 前缀的理由：「让这些元键在字典序上排在记录条目之前」。第二层是集合标识：元数据键用 `$CM_名字`，文档键用 `集合ID_$SI` 加 4 字节大端序 seq_id（`get_seq_id_collection_prefix()` 拼出 `to_string(collection_id) + "_$SI"`）。第三层是具体 ID：id 映射键是 `集合ID_$DI_用户id`。

**seq_id 用大端 4 字节而不是十进制串。** `StringUtils::serialize_uint32_t` 把数值按 `>>24` 到 `&0xFF` 顺序写成 4 字节，`get_seq_id_key` 的注释直接写了理由：「不能简单用 `std::to_string`，因为我们要保住字节序」。这样 `scan(prefix)` 得到的就是按 seq_id 升序的文档流 —— 加载集合时顺序天然正确，不需要额外排序。

**前缀扫描是主要的遍历手段。** `scan_fill(prefix, values)` 从 `Seek(prefix)` 开始，`key().starts_with(prefix)` 为真就收集值；`scan(prefix)` 返回一个裸 `rocksdb::Iterator*` 交给调用方自己删。`CollectionManager::load` 用 `$CM` 扫集合、`AuthManager` 用 `$KP` 扫 API Key、`BatchedIndexer` 用 `$RL_` 扫待处理请求 —— 三个主要加载路径都建立在这一个前缀扫描原语上。

**快照用 RocksDB 自己的 Checkpoint。** `create_check_point` 调 `rocksdb::Checkpoint::Create(db, ...)` 再 `CreateCheckpoint(path)`，产出的是一个可以独立打开的硬链接副本。`reload(clear_state_dir, snapshot_path)` 是它的逆操作：`unique_lock` 下 `delete db`、可选地删掉整个 state 目录、可选地把快照目录拷进来（`copy_dir` 优先用硬链接，失败才复制）、重建目录、`init_db()` 重开。这两个方法构成了 Raft 快照的存储侧全部实现。

## 怎么实现的

**读路径分两级判存在。** `contains(key)` 先 `KeyMayExist`（存疑才继续），令 `value_found` 为真就直接返回 `true`；否则再 `Get` 判 `status.ok() && !status.IsNotFound()`。这是为了避开 bloom filter 层的假阳性开销。`get(key, value)` 返回三值枚举 `StoreStatus`（`FOUND` / `NOT_FOUND` / `ERROR`）而不是 bool —— 因为调用方需要区分「没有」与「出错」，`doc_id_to_seq_id` 就靠这个差异给出 404 还是 500。

**写路径分单条与批。** `insert(key, value)` 是一次 `Put`；`batch_write(WriteBatch&)` 是一次 `Write`。集合的 `batch_index` 把「新文档」的两次写（`$DI` 映射 + `$SI` 正文）塞进一个 `WriteBatch`，而「更新文档」只写 `$SI`（因为 `$DI` 映射不变）。批写失败时它会调 `remove_document` 把内存索引回滚掉 —— **这里没有事务，回滚是手写的补偿逻辑**。

**删除整段范围用 `delete_range`。** `BatchedIndexer` 在请求处理完后用 `store->delete_range(req_key_prefix, req_key_prefix + serialize_uint32_t(UINT32_MAX))` 清掉一个请求的所有分块日志；这是 RocksDB 的 range tombstone，比逐个 `Delete` 便宜。

**复制靠 WAL 的迭代器。** `get_updates_since(seq_number, max_updates)` 是这个类里最长的方法：先取 `GetLatestSequenceNumber()`，把请求的 `0` 归一成 `1`（注释「GetUpdatesSince(0) == GetUpdatesSince(1)」），若请求号正好是「最新+1」就返回空列表表示副本已追平；否则 `GetUpdatesSince(seq_number, &iter)`，失败或迭代器无效都返回 400 加一段中文可读的说明（「主库的 WAL 条目可能已过期，它们只保留 24 小时」）。成功时逐批取出 `batch.writeBatchPtr->Data()` 塞进 vector，并在第一批校验 `batch.sequence == seq_number`，不匹配同样报 400。

**容量与内存有专用入口。** `flush()` 调 `db->Flush()`；`print_memory_usage()` 读 `rocksdb.estimate-table-readers-mem` 与 `rocksdb.cur-size-all-mem-tables` 两个属性打日志；`_get_db_unsafe()` 只在测试里用（`store_test.cpp` 直接拿裸 DB 回放 WAL 到副本）。`init_db` 失败时若错误码是 `kIOError`，会额外打一段「数据目录可能被另一个 Typesense 实例占用，若确定不是请删掉 LOCK 文件」的提示 —— 这是一条面向运维的可用性提示，写在代码里而不是文档里。

**目录布局是三层并列。** `data_dir` 下有 `db/`（主库）、`state/`（Raft 日志/元数据/快照）、`meta/`（house-keeping 库）。主库禁 WAL（Raft 负责），meta 库开 WAL 且 TTL 24 小时、上限 1024MB。Raft 快照时 `on_snapshot_save` 先 `create_check_point` 把主库拷成 `db_snapshot`，再 `writer->add_file` 逐文件登记。

## 关键取舍

**源码事实：** 构造函数参数 `disable_wal = true` 是默认值，而注释与调用点共同表明「主库禁用、副本启用」是设计意图，但 `Store` 自己没有「我是主库还是副本」的概念 —— 这个角色信息完全由外部构造参数决定。**源码事实：** merge operator 类名叫 `UInt64AddOperator`，实现里的序列化/反序列化用的都是 32 位函数，名字与行为不一致。**源码事实：** `get_updates_since` 里把 `seq_number_org == 0` 强制改成 `1`，并在注释里说明「GetUpdatesSince(0) == GetUpdatesSince(1)」，这是对 RocksDB API 语义的一层补偿。**源码事实：** `scan()` 返回裸 `rocksdb::Iterator*`，由调用方负责 `delete`；`scan_fill()` 则内部管好。同一个类里两种所有权风格并存。**源码事实：** `create_check_point` 不修改 `*checkpoint_ptr` 的归属，调用方（`raft_server.cpp`）用 `std::unique_ptr<rocksdb::Checkpoint> checkpoint_guard(checkpoint)` 接管。

**架构推论：** 把「六类数据塞进一个 KV 空间」而不是分成多个 ColumnFamily，好处是快照只需一次 Checkpoint、恢复只需一次目录替换；代价是**所有数据共享同一套 compaction 策略**，请求日志（写多读少、马上删）与文档正文（读多写少、长期存）在同一棵 LSM 树里互相影响写放大。

**架构推论：** 用 `$` 前缀让元数据排在前面，是一个「靠字典序做命名空间」的经典手法。它没有强制隔离（任何人写一个 `$` 开头的键都能污染元数据区），但在单写者（Raft 串行）的架构里这个风险被封住了。

**架构推论：** 大端序 seq_id 让前缀扫描直接得到有序流，这省掉了「加载后排序」这一步。代价是**键里不能再插入别的语义** —— 否则字节序假设就破了。`get_seq_id_key` 与 `get_doc_id_key` 两种拼法（一个带集合 ID、一个带 doc_id）也说明这套键设计是逐类手写的，没有统一的编码器。

**架构推论：** 复制路径建立在 RocksDB 的 WAL 上而不是自建日志，这是一条很深的耦合：副本的追平语义、过期语义、批边界全都继承自 RocksDB。好处是不用自己实现日志段管理；代价是**换存储引擎等于重写复制**。

**而有一处主核明显更强：WAL 是数据库自己的、而非存储引擎的。** 主核 `engine/db/` 自持 `wal/`（`wal.c`、`wal_group.c`、`wal_hdr.c`、`recovery.c`），日志格式、组提交、恢复点、LSN 语义都由数据库控制，因此可以做到「页修改前先写日志」的严格顺序；这里的复制日志语义寄生在 RocksDB 的 `GetUpdatesSince` 上，一旦 RocksDB 的 WAL 过期就不可恢复，且无法参与跨引擎的事务边界。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/store.h` | `Store` | 唯一的 KV 封装：连接参数、读写、扫描、快照、重载 |
| `include/store.h` | `UInt64AddOperator` | merge operator，让 `Merge` 变成整数自增 |
| `include/store.h` | `StoreStatus` | 三值读结果：`FOUND` / `NOT_FOUND` / `ERROR` |
| `include/store.h` | `disableWAL` | 主库禁 WAL（Raft 负责）、副本启用 |
| `include/store.h` | `WAL_ttl_seconds` | WAL 保留 24 小时，过期后副本追不平 |
| `include/store.h` | `batch_write` | 一次 `WriteBatch` 提交多键 |
| `include/store.h` | `scan_fill` | 前缀扫描并收集值，内部管迭代器 |
| `include/store.h` | `delete_range` | 按区间删除，用于清理请求日志 |
| `include/store.h` | `get_updates_since` | 从 WAL 取增量批，复制路径的核心 |
| `include/store.h` | `create_check_point` | RocksDB Checkpoint，Raft 快照的存储侧 |
| `include/store.h` | `reload` | 清目录 / 拷快照 / 重开库，快照装载的逆操作 |
| `include/collection.h` | `COLLECTION_META_PREFIX` / `SEQ_ID_PREFIX` / `DOC_ID_PREFIX` | `$CM` / `$SI` / `$DI` 三类键前缀 |
| `include/collection.h` | `COLLECTION_NEXT_SEQ_PREFIX` / `COLLECTION_OVERRIDE_PREFIX` | `$CS` / `$CO` |
| `src/collection.cpp` | `get_seq_id_collection_prefix` | `集合ID_$SI`，配合大端 4 字节 seq_id |
| `src/collection.cpp` | `get_seq_id_key` / `get_doc_id_key` | 文档键 / id 映射键 |
| `src/collection.cpp` | `batch_index` | 新文档两次写进一个 `WriteBatch`，更新只写一次 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [RocksDB Wiki：Checkpoints](https://github.com/facebook/rocksdb/wiki/Checkpoints)
- [RocksDB Wiki：Merge Operator](https://github.com/facebook/rocksdb/wiki/Merge-Operator)
- [RocksDB Wiki：WriteBatch 与 WAL](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 自持存储层（pager/heap/WAL/B-tree），Typesense 把存储层整体外包给 RocksDB。这是一个「自研 vs 借用」的经典分野，两者的代价结构完全不同。

**其一，WAL 归属决定复制能力。** 主核的 WAL 是自己的，日志格式可随需演进、恢复点可精确控制；Typesense 的复制日志语义寄生在 RocksDB 的 `GetUpdatesSince` 上，WAL 一过期就只能全量重同步。对 agent 的启示：**只要你的系统需要「增量同步」或「精确恢复」，日志必须是自己的**，借用底层引擎的日志就等于接受它的过期策略。

**其二，前缀即命名空间。** `$CM` / `$SI` / `$DI` / `$RL_` 用字典序把数据分区，代价是「命名冲突」只剩约定而无强制。对 agent 的启示：**单 KV 里做多类数据隔离，前缀是最便宜的手段**；但必须同时给出「列出所有前缀」的诊断入口，否则遗忘的临时键会永久占空间（`$RL_` 就靠 `delete_range` 定期清理）。

**其三，快照的两级操作。** 主库做 Checkpoint（硬链接级复制，秒级），Raft 再把它登记进快照目录。对 agent 的启示：**快照应尽量用「写时复制/硬链接」而不是逐条导出**，前者是 O(1) 元数据操作、后者是 O(数据量) IO。

**其四，三值返回是必要的。** `StoreStatus` 而不是 `bool` 让调用方能区分「不存在」与「存储出错」。对 agent 的启示：**存储层的「查不到」与「查失败」必须分开返回**，否则 API 层只能统一给 404，把真实故障伪装成正常空结果。

**其五，回滚必须写在调用点。** `batch_index` 在写盘失败后手写「删内存索引 + 重新索引旧文档」的补偿。对 agent 的启示：**没有事务的存储上做双写，必须在每一处双写点写明补偿逻辑**，并且要有测试覆盖「写盘失败」这条路径 —— 它平时永远不会跑到。
