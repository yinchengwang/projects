---
project: rocksdb
feature: memtable-skiplist
title: MemTable 与并发跳表
page_type: feature
schema_version: 1
refs:
  - path: db/memtable.h
    symbols: [MemTable, MemTableList, MemTableListVersion]
  - path: memtable/skiplist.h
    symbols: [SkipList, Insert, FindGreaterOrEqual, FindLessThan, FindLast]
---

## 一句话职责

用跳表在内存里维护按内键排序的写缓冲，并通过「active → immutable → flush」的生命周期让写入与刷盘并发进行。

## 机制是什么

**RocksDB 的每个 ColumnFamily 有一个 active memtable 接收写入，以及零个或多个 immutable memtable 等待刷盘**。`db/memtable.h` 的注释（第 86–93 行）写得很清楚：「For each CF, rocksdb maintains an active memtable that accept writes, and zero or more sealed memtables that we call immutable memtables」，并说明 `MemTableList` 维护 `ReadOnlyMemTable` 对象的列表，甚至支持「direct ingestion of an immutable memtable with custom implementation」。**核心接口被拆成 `ReadOnlyMemTable` 与 `MemTable` 两层**——前者是只读视图，后者加上写入能力。这样做的好处是 immutable memtable 可以用自定义实现注入，读路径只依赖只读接口。

**底层排序结构是跳表**。`memtable/skiplist.h` 的 `SkipList<Key, Comparator>` 默认 `max_height = 12`、`branching_factor = 4`，插入时随机决定层数。文件头的「Thread safety」段是本机制最精华的部分：写入需要外部同步（mutex），读取只需要保证「skip list 在读取期间不被销毁」，**除此之外读完全无锁**。它依赖三条不变式：(1) 分配的节点直到跳表销毁才删除；(2) 节点链入后除 next/prev 指针外内容不可变，插入用 release-store 发布；(3) 节点一旦发布就不可变。**「用不可变性 + 单向发布换取无锁读」是这里的核心设计**。

**并发插入是可选路径**：`MemTable::Add` 的 `allow_concurrent` 参数决定走 `InsertKey`（单写者）还是 `InsertKeyConcurrently`（并发写者），后者配合 `MemTablePostProcessInfo` 批量合并计数。**「同一结构支持两种并发模式」让写线程组既能串行也能并行**。

**active 与 immutable 两态解决的正是「写入不能等刷盘」**：写线程只碰 active memtable，flush 只碰 immutable，读路径通过 `MemTableListVersion` 这个不可变视图同时看到两者。**「用不可变视图分割并发」比「用锁保护整体」更容易推理**——读不需要知道 flush 推进到哪一步，只需要知道自己拿到的是哪个版本的列表。

**引用计数是第二层保护**：memtable 初始引用计数为零，调用方必须先 `Ref()`。SuperVersion 持有当前 active memtable 的指针与 immutable 列表的一份引用；只要有人还持有 SuperVersion，对应的 memtable 就不能被释放。**「版本对象持有引用」让「换版本」与「释放旧内存」解耦**。

**跳表有两个实现**：`SkipList` 与 `InlineSkipList`。后者把节点元数据内联分配以减少指针跳转，是 memtable 的常用实现；两者都遵守同一条纪律——**节点只增不删、链入后不可变**。

## 怎么实现的

**`MemTable::Add`（`db/memtable.cc`（第 1133 行））先把记录编码成连续字节**：`key_size varint32 + key bytes + 8-byte packed sequence/type + value_size varint32 + value bytes + checksum`。内键长度固定是 `key_size + 8`，其中 8 字节由 `PackSequenceAndType(s, type)` 生成——**排序键里内嵌了版本号，这正是 MVCC 快照的物理基础**。`table_` 是主表，`range_del_table_` 专门存 range tombstone，后者强制走 SkipList 以支持并发插入（注释第 1154–1157 行解释：`AddLogicallyRedundantRangeTombstone` 会在读路径上插入墓碑）。

**插入成功后更新元数据**：非并发路径用 `num_entries_.FetchAddRelaxed(1)` 等原子加法维护条目数、数据大小、删除数；还会按需向 prefix bloom filter 添加 key（`bloom_filter_->Add(prefix_extractor_->Transform(key_without_ts))`）——**memtable 内部也有一层 bloom，用于加速前缀查询**。最后调用 `UpdateFlushState()`，当 memtable 超过 `write_buffer_size` 时触发 flush 调度。

**查询路径 `MemTable::Get`（`db/memtable.cc`（第 1596 行））与 `NewIterator`（第 746 行）**都基于跳表的 `FindGreaterOrEqual` / `FindLessThan` / `FindLast`。`LookupKey` 把内部键编码成「目标 user key + 最大 sequence」，跳表按内键排序后，`FindGreaterOrEqual` 定位到「同 user key 且 sequence 不大于快照」的第一个位置。**「查找即 seek」让点查和范围扫描共用同一索引结构**。

**`MemTableList` / `MemTableListVersion`** 管理 immutable 列表：flush 线程通过 `PickMemtablesToFlush` 挑出要刷的 memtable，`FlushJob::WriteLevel0Table` 写完后通过 `InstallMemtableFlushResults` 把结果安装回版本。注释强调「MemTables are reference counted. The initial reference count is zero and the caller must call Ref() at least once」——**引用计数贯穿 memtable 的整个生命周期，避免刷盘时读路径访问已释放内存**。

**校验是可选的**：`MemTable::Add` 按 `moptions_.protection_bytes_per_key` 在编码尾部预留保护字节，为 0 时整条记录不写校验。**「保护字节数可配置」让同一份编码同时支持「高性能默认」与「严格校验」两种部署**。

**插入失败是显式的**：单写路径 `table->InsertKey(handle)` 与并发路径 `table->InsertKeyConcurrently(handle)` 都返回 `bool`，为假时 `MemTable::Add` 返回 `Status::TryAgain("key+seq exists")` 而不是断言。**内部键（user key + sequence）重复说明上游序号分配出了问题，这个错误必须能被上层看到**。

**flush 触发在插入之后**：`UpdateFlushState()` 依据 `write_buffer_size` 与条目数判断是否需要把 active 转为 immutable 并调度 flush。**触发点放在写入末尾而不是写入中间，保证 memtable 状态在一条记录粒度上始终自洽**。

## 关键取舍

**源码事实：** `db/memtable.h`（1086 行）第 86–93 行注释明确 active/immutable memtable 划分与 `MemTableList` 持 `ReadOnlyMemTable` 列表，第 109–110 行规定引用计数规则。`memtable/skiplist.h`（522 行）第 10–30 行「Thread safety」段声明写需外部同步、读无内部锁，不变式是「Allocated nodes are never deleted until the SkipList is destroyed」与「contents of a Node except for the next/prev pointers are immutable after the Node has been linked」。构造函数默认 `max_height = 12, branching_factor = 4`（第 54–55 行）。`db/memtable.cc` 第 1133 行 `MemTable::Add` 按 `key_size + 8` 编码内键，第 1154–1157 行说明 range deletion table 强制用 SkipList 支持并发插入，第 1217–1223 行向 prefix bloom 添加 key。

**架构推论：** 「节点永不删除、只增不改」把并发控制简化为发布顺序问题——**用内存换锁，符合 LSM 的 append-only 气质**。

**架构推论：** 「只读接口与可写接口分离」让 immutable memtable 可以自定义实现（如直接注入的 SST-backed 只读表）——**接口分层带来实现可替换性**。

**架构推论：** 「内键内嵌 sequence」让同一个跳表天然支持多版本与快照，不需要额外的版本链——**MVCC 是排序规则的副产品**。

**架构推论：** 「两种插入路径」是对写线程组的适配：单写者简单、多写者并行，代价是两个代码路径都要维护。

**而有一处主核明显更强：「页面级的统一缓冲池」。** RocksDB 的 memtable 是写专用结构，刷盘后数据进入 SST 由 block cache 单独缓存，**写缓冲与读缓存是两套机制**。主核的 `storage/pager.c` 用统一 buffer pool 管理所有页（无论来自 heap、btree 还是 index），配合 `pager_frame.c` 的 pin/unpin 与 `pg_locks`-风格锁表——**「一个统一的页缓存」让内存预算与淘汰策略只有一个决策点**。对 agent 工程而言，**「写入缓冲和读取缓存要不要统一」是架构早期就要定的问题**。

对 agent 工程最直接的价值有五条。其一，**「不可变发布 + 单向指针」**：agent 的共享状态更新可用 copy-on-write 发布，读侧无锁。其二，**「读写接口分离」**：agent 的记忆写入者与查询者用不同接口。其三，**「版本号内嵌到排序键」**：agent 的事件日志要按 (key, version) 排序。其四，**「引用计数贯穿生命周期」**：agent 的长任务持有对象要显式 pin。其五，**「内存预算要统一决策点」**：不要写缓冲与读缓存各管各的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `db/memtable.h` | `MemTable` | 可写内存表（1086 行） |
| `db/memtable.h` | `MemTableList` | immutable memtable 列表 |
| `db/memtable.h` | `MemTableListVersion` | 版本化的只读视图 |
| `memtable/skiplist.h` | `SkipList` | 有序索引（默认高 12、分支 4） |
| `memtable/skiplist.h` | `Insert` | 发布节点（release-store） |
| `memtable/skiplist.h` | `FindGreaterOrEqual` / `FindLessThan` / `FindLast` | 无锁查找与定位 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [SkipList 源码：memtable/skiplist.h](https://github.com/facebook/rocksdb/blob/main/memtable/skiplist.h)
- [RocksDB Wiki: MemTable](https://github.com/facebook/rocksdb/wiki/MemTable)
- [LevelDB 实现解析：SkipList](https://github.com/google/leveldb/blob/main/db/skiplist.h)

## 与主核 / AI 的关系

RocksDB 的 memtable 与主核（多模态数据库内核 `engine/db/`）的 `storage/pager.c` + `index/btree.c` 在「**内存中如何组织待落盘的有序数据**」这个问题上给出两种截然不同的答案。

**「跳表 vs B+ 树」是最根本的差异。** RocksDB 的 `SkipList` 是 append-only 的链表式结构，节点永不删除；主核的 `index/btree.c` 是可原地修改的 B+ 树，配合 `btree_page.c` 的分裂/合并与 `pager.c` 的页面置换。**LSM 把随机写变成顺序追加，B+ 树把随机写限制在页内**——**前者优化写吞吐，后者优化点查与范围查询的确定性延迟**。

**「immutable memtable 刷盘 vs B+ 树页面回写」是第二种差异。** RocksDB 的 `FlushJob::WriteLevel0Table` 把整个 memtable 一次性写成 SST；主核通过 pager 的脏页标记与 checkpoint 做增量回写。**「整批 immutable 刷盘」让 I/O 顺序化，「逐页回写」让 I/O 更均匀但更随机**。

**「sequence 内嵌排序键 vs MVCC 版本链」是第三种差异。** RocksDB 把版本信息编码进内键尾部 8 字节；主核的 `txn/mvcc.c` 用显式的版本链与 `xmin/xmax` 判断可见性。**前者让多版本成为索引的内生性质，后者让版本信息可读可查**。

**「无锁读 + 引用计数 vs latch/lock 规则」是第四种差异。** RocksDB 的 skiplist 读无锁、靠引用计数保护生命周期；主核的 `common/latch.c` 强制入口成对 `latch_lock()` / `latch_unlock()`，锁状态可通过 `lockstat.c` 观测——**主核在可观测性上更强**。

**而有一处主核明显更强：「内存状态可查询」。** 主核有 `pg_stat_activity`-风格的锁等待视图（对应 `common/lockstat.c`）与页面状态表；RocksDB 的 memtable 大小、条目数虽有 statistics，但**缺少统一的「当前哪个 memtable 处于什么状态、被谁 pin 住」的系统视图**。

对 agent 工程最直接的价值有五条。其一，**「不可变发布 + 单向指针」**：agent 的共享状态更新可用 copy-on-write 发布。其二，**「读写接口分离」**：agent 的记忆写入者与查询者用不同接口。其三，**「版本号内嵌到排序键」**：事件日志按 (key, version) 排序。其四，**「引用计数贯穿生命周期」**：长任务持有对象要显式 pin。其五，**「内存状态可查询」**：agent 运行时要能回答「哪个缓冲被谁占用」。
