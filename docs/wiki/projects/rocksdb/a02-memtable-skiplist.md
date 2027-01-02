---
project: rocksdb
feature: memtable-skiplist
title: MemTable 与并发跳表
page_type: feature
schema_version: 2
refs:
  - path: db/memtable.h
    symbols: [MemTable, MemTableList, MemTableListVersion]
  - path: memtable/skiplist.h
    symbols: [SkipList, Insert, FindGreaterOrEqual, FindLessThan, FindLast]
---

<figure class="wiki-viz" data-viz="rocksdb-a02-memtable-skiplist" data-kind="flow-chart" data-title="MemTable 与并发跳表：active/immutable 写缓冲与无锁读跳表"></figure>

## 一句话职责


用跳表在内存里维护按内键排序的写缓冲，并通过「active → immutable → flush」的生命周期让写入与刷盘并发进行。

每个列簇用一棵可并发插入的跳表做写缓冲（active MemTable），写满后封存为 immutable 交由后台顺序刷成 SST；记录按 internal key（user key + 8 字节序号/类型）排序，读路径通过 MemTableListVersion 的不可变视图与引用计数同时看到 active 与所有 immutable，无需为读加锁。

## 先讲个场景

你往 RocksDB 连续写 10 万条键值。如果每条都直接改磁盘上的有序结构，写吞吐会被随机 I/O 拖垮。RocksDB 的办法是：先全部写进内存里一个有序的结构——MemTable；等它攒到 `write_buffer_size`（默认 64 MB）附近，就把它封存为 immutable，另开一个新的 active 接收后续写入，同时让后台线程把这个不可变的内存表顺序写成一个 SST 文件。

这里有两个同时要解决的问题。第一，**内存里的有序结构要能被多个写线程并发插入**——`allow_concurrent_memtable_write` 打开时，一批记录由多个线程并行写进同一棵跳表，靠的是「节点链入后不再改动 + release-store 发布」的无锁读不变式。第二，**读线程要同时看到 active 和所有 immutable**，而且不能在后台刷盘释放旧内存的时候读到悬空指针——靠的是 `MemTableListVersion` 这个不可变视图加引用计数。

这一页讲的就是这两件事：一个把随机写变顺序写的写缓冲区，以及一棵为并发而生的跳表。

## 数据结构长什么样



### MemTable 的成员：一棵跳表，两套统计

`class MemTable final : public ReadOnlyMemTable` 的核心成员（`db/memtable.h`）：

- `KeyComparator comparator_`：包着 `InternalKeyComparator`，比较两个 internal key。
- `const ImmutableMemTableOptions moptions_`：`write_buffer_size`、`arena_block_size`、`protection_bytes_per_key`、是否启用 prefix bloom、`allow_data_in_errors` 等。
- `AllocTracker mem_tracker_` 与 `ConcurrentArena arena_`：所有节点内存都从 arena 分配；`ConcurrentArena` 让多个写线程无锁地向 arena 申请内存块。
- `std::unique_ptr<MemTableRep> table_` 与 `range_del_table_`：主跳表与范围删除跳表。
- 一组 `RelaxedAtomic<uint64_t>`：`data_size_`、`num_entries_`、`num_deletes_`、`num_range_deletes_`。
- `std::atomic<SequenceNumber> first_seqno_`、`earliest_seqno_`：本表第一条记录与建表时的 db 序号。
- `std::unique_ptr<DynamicBloom> bloom_filter_`：可选的按前缀的 bloom。
- `std::atomic<FlushStateEnum> flush_state_`：`FLUSH_NOT_REQUESTED` / `FLUSH_REQUESTED` / `FLUSH_SCHEDULED`。
- `RelaxedAtomic<bool> is_immutable_`、`port::RWMutex immutable_mutex_`、`is_range_del_table_empty_`。

### MemTableRep：抽象接口，SkipList 是最常见实现

`table_` 的静态类型是 `MemTableRep`——一个抽象基类，定义 `InsertKey`、`InsertKeyConcurrently`、`Get`、`NewIterator`、`Allocate`、`ApproximateMemoryUsage`。具体实现由 `MemTableRepFactory` 决定：`SkipListFactory`（memtable 默认）、`InlineSkipList`、`HashSkipListRep`、`HashLinkListRep`、`VectorRep` 等。`MemTable::Add` 只调 `table->Allocate(encoded_len, &buf)` 拿到写缓冲区，再调 `InsertKey(handle)` 或 `InsertKeyConcurrently(handle)`。

### SkipList 节点与层级

`memtable/skiplist.h` 的 `SkipList<Key, Comparator>` 是一个模板：`max_height` 默认 12，`branching_factor` 默认 4（构造参数可改）。每个节点保存 key、一个 `std::atomic<Node*>` 的 next 指针数组（第 0 层数组长度总等于 max_height，更高层的指针存放在节点尾部的内联空间里，这就是 `InlineSkipList` 省内存的做法），以及前驱指针 `prev_` 用于反向遍历。插入时用 `RandomHeight()` 决定层数：以 1/branching_factor 的概率上升一层。查找 `FindGreaterOrEqual` 从最高层开始，逐层向右跳过不大于目标的节点，再下降一层，直到第 0 层找到第一个比较结果 >= 0 的节点——均摊 O(log n)。

### MemTablePostProcessInfo：并发路径的局部计数器

`struct MemTablePostProcessInfo { uint64_t data_size, num_entries, num_deletes, num_range_deletes; }`。并发插入时，多个线程各自的 `MemTableInserter` 把这些增量累加在自己线程局部的结构里，等这一批全部插入完后一次性 `PostProcess` 到 MemTable 的原子计数器上。这样一个批次 N 条记录只做一次原子加，而不是 N 次。

### 节点内存里的三条指针带

跳表的每个节点由 `Node` 表示，分配时一次性申请 `sizeof(Node) + (height - 1) * sizeof(std::atomic<Node*>) + max_height * sizeof(Node*)` 左右的空间：第 0 层的 next 数组长度为 max_height（让步进时不必检查层数），更高层的 next 指针紧随其后。`InlineSkipList` 版本把 key 与 value 也内联在同一个节点块里——`MemTableRep::Allocate` 给出一段 `buf`，`MemTable::Add` 往 `buf` 写编码好的记录，然后 `InsertKey` 只把 `KeyHandle`（指向 buf 的指针）链进跳表，跳表不对 key 内容再做一次拷贝。

### 编码后的记录与节点不是同一层

`buf` 里是 `[varint key_len][user key][seq+type 8B][varint val_len][value][checksum]`；跳表的节点里存的是 `KeyHandle`（指向这段 buf 的地址）与 next 指针。`KeyComparator` 拿到两个 `KeyHandle` 后，先读开头的 varint 得到长度，跳过它取 internal key，再交给 `InternalKeyComparator` 比较。这种「记录在 arena、节点在跳表」的两段式布局，使同一条记录只存一份，跳表各层的指针只指向它。

### 并发 arena 与内存跟踪

`ConcurrentArena` 是 `Arena` 的并发版本：每个写线程从它那里领一整块连续空间（默认 `arena_block_size`，常见为 256KB 左右），之后在自己的块内用简单的指针递增分配，从而避免多线程争抢同一个空闲链表。arena 只在 MemTable 析构时随 `~ConcurrentArena` 整块释放，所以节点永远不会被单独回收。`AllocTracker` 则把每次从 arena 申请的内存记账（在 `WriteBufferManager` 打开时计入全局写缓冲预算，用来触发写停滞）。

## 机制是什么


**RocksDB 的每个 ColumnFamily 有一个 active memtable 接收写入，以及零个或多个 immutable memtable 等待刷盘**。`db/memtable.h` 的注释写得很清楚：「For each CF, rocksdb maintains an active memtable that accept writes, and zero or more sealed memtables that we call immutable memtables」，并说明 `MemTableList` 维护 `ReadOnlyMemTable` 对象的列表，甚至支持「direct ingestion of an immutable memtable with custom implementation」。**核心接口被拆成 `ReadOnlyMemTable` 与 `MemTable` 两层**——前者是只读视图，后者加上写入能力。这样做的好处是 immutable memtable 可以用自定义实现注入，读路径只依赖只读接口。

**底层排序结构是跳表**。`memtable/skiplist.h` 的 `SkipList<Key, Comparator>` 默认 `max_height = 12`、`branching_factor = 4`，插入时随机决定层数。文件头的「Thread safety」段是本机制最精华的部分：写入需要外部同步（mutex），读取只需要保证「skip list 在读取期间不被销毁」，**除此之外读完全无锁**。它依赖三条不变式：(1) 分配的节点直到跳表销毁才删除；(2) 节点链入后除 next/prev 指针外内容不可变，插入用 release-store 发布；(3) 节点一旦发布就不可变。**「用不可变性 + 单向发布换取无锁读」是这里的核心设计**。

**并发插入是可选路径**：`MemTable::Add` 的 `allow_concurrent` 参数决定走 `InsertKey`（单写者）还是 `InsertKeyConcurrently`（并发写者），后者配合 `MemTablePostProcessInfo` 批量合并计数。**「同一结构支持两种并发模式」让写线程组既能串行也能并行**。

**active 与 immutable 两态解决的正是「写入不能等刷盘」**：写线程只碰 active memtable，flush 只碰 immutable，读路径通过 `MemTableListVersion` 这个不可变视图同时看到两者。**「用不可变视图分割并发」比「用锁保护整体」更容易推理**——读不需要知道 flush 推进到哪一步，只需要知道自己拿到的是哪个版本的列表。

**引用计数是第二层保护**：memtable 初始引用计数为零，调用方必须先 `Ref()`。SuperVersion 持有当前 active memtable 的指针与 immutable 列表的一份引用；只要有人还持有 SuperVersion，对应的 memtable 就不能被释放。**「版本对象持有引用」让「换版本」与「释放旧内存」解耦**。

**跳表有两个实现**：`SkipList` 与 `InlineSkipList`。后者把节点元数据内联分配以减少指针跳转，是 memtable 的常用实现；两者都遵守同一条纪律——**节点只增不删、链入后不可变**。

### 不可变视图与引用计数：为什么读不需要锁

`MemTableList` 维护的是「版本化」的只读表列表：每次有表加入或移除，就创建一个新的 `MemTableListVersion`，旧的版本由还在使用它的 SuperVersion 持有。读线程在 `SuperVersion` 里同时拿到 active 指针与 immutable 列表版本，调用 `Ref()` 之后，这个视图的内容不会改变，对应的 MemTable 也不会被销毁。写线程只改 active 的内部数据结构（跳表节点只增不删），读线程用无锁查找，两者唯一的交汇点是 `LastPublishedSequence` 发布的新节点。

## 怎么实现的


**`MemTable::Add`（`db/memtable.cc`）先把记录编码成连续字节**：`key_size varint32 + key bytes + 8-byte packed sequence/type + value_size varint32 + value bytes + checksum`。内键长度固定是 `key_size + 8`，其中 8 字节由 `PackSequenceAndType(s, type)` 生成——**排序键里内嵌了版本号，这正是 MVCC 快照的物理基础**。`table_` 是主表，`range_del_table_` 专门存 range tombstone，后者强制走 SkipList 以支持并发插入（解释：`AddLogicallyRedundantRangeTombstone` 会在读路径上插入墓碑）。

**插入成功后更新元数据**：非并发路径用 `num_entries_.FetchAddRelaxed(1)` 等原子加法维护条目数、数据大小、删除数；还会按需向 prefix bloom filter 添加 key（`bloom_filter_->Add(prefix_extractor_->Transform(key_without_ts))`）——**memtable 内部也有一层 bloom，用于加速前缀查询**。最后调用 `UpdateFlushState()`，当 memtable 超过 `write_buffer_size` 时触发 flush 调度。

**查询路径 `MemTable::Get`（`db/memtable.cc`）与 `NewIterator`**都基于跳表的 `FindGreaterOrEqual` / `FindLessThan` / `FindLast`。`LookupKey` 把内部键编码成「目标 user key + 最大 sequence」，跳表按内键排序后，`FindGreaterOrEqual` 定位到「同 user key 且 sequence 不大于快照」的第一个位置。**「查找即 seek」让点查和范围扫描共用同一索引结构**。

**`MemTableList` / `MemTableListVersion`** 管理 immutable 列表：flush 线程通过 `PickMemtablesToFlush` 挑出要刷的 memtable，`FlushJob::WriteLevel0Table` 写完后通过 `InstallMemtableFlushResults` 把结果安装回版本。注释强调「MemTables are reference counted. The initial reference count is zero and the caller must call Ref() at least once」——**引用计数贯穿 memtable 的整个生命周期，避免刷盘时读路径访问已释放内存**。

**校验是可选的**：`MemTable::Add` 按 `moptions_.protection_bytes_per_key` 在编码尾部预留保护字节，为 0 时整条记录不写校验。**「保护字节数可配置」让同一份编码同时支持「高性能默认」与「严格校验」两种部署**。

**插入失败是显式的**：单写路径 `table->InsertKey(handle)` 与并发路径 `table->InsertKeyConcurrently(handle)` 都返回 `bool`，为假时 `MemTable::Add` 返回 `Status::TryAgain("key+seq exists")` 而不是断言。**内部键（user key + sequence）重复说明上游序号分配出了问题，这个错误必须能被上层看到**。

**flush 触发在插入之后**：`UpdateFlushState()` 依据 `write_buffer_size` 与条目数判断是否需要把 active 转为 immutable 并调度 flush。**触发点放在写入末尾而不是写入中间，保证 memtable 状态在一条记录粒度上始终自洽**。

### 构造函数与 arena 初始化

`MemTable::MemTable(const InternalKeyComparator& comparator, const ImmutableOptions& ioptions, const MutableCFOptions& mutable_cf_options, WriteBufferManager* write_buffer_manager, SequenceNumber earliest_seq, uint32_t column_family_id, FlushInitiator* flush_initiator)`：保存比较器、由 `ioptions` 与 `mutable_cf_options` 合成 `ImmutableMemTableOptions moptions_`、算好 `kArenaBlockSize`、构造 `mem_tracker_` 与 `arena_`、`table_ = MemTableRepFactory::CreateMemTableRep(...)` 建跳表、若启用 prefix bloom 则建 `DynamicBloom`，并把 `first_seqno_` 置为 0、`earliest_seqno_` 置为传入值、`flush_state_` 置为 `FLUSH_NOT_REQUESTED`。

### KeyComparator 的比较逻辑

`MemTable::KeyComparator::operator()(const char* prefix_len_key1, const char* prefix_len_key2)`：两个入参都指向「varint32 长度 + internal key」的缓冲区开头。先解码出长度，跳过前缀，把后面的 internal key 交给 `InternalKeyComparator` 比较——即先比 user key，再比 sequence（降序），再比 type。`FindGreaterOrEqual` 就是靠这个比较器在跳表里定位 `LookupKey` 的插入点。

### Get 的判断分支

`MemTable::Get(const LookupKey& key, std::string* value, SequenceNumber* seq, const ReadOptions& readopts, bool* is_bloom_filter_checked, ...)`：构造一个 `MemTableIterator` 并 Seek 到 `key.internal_key()`；若找到的节点 user key 与查找键相同且序号不超过快照，就按类型分派——`kTypeValue` 取 value 写回，`kTypeDeletion`/`kTypeSingleDeletion` 记 NotFound 并设置 `seq`，`kTypeMerge` 则把底值与后续合并操作交给 merge 逻辑；`kTypeRangeDeletion` 不在主表里，由 `GetFromRangeDelTable` 另查再判断该 user key 是否落在某个范围墓碑里。若启用了 prefix bloom 而 `MayContain` 为假，直接返回未找到，跳过整个跳表查找。

### 单删与范围删的特殊处理

`kTypeSingleDeletion` 与 `kTypeDeletion` 都进主表，区别在 compaction 阶段的处理规则；`kTypeRangeDeletion` 进 `range_del_table_`，当 `is_range_del_table_empty_` 为真时 Get 直接跳过这张表。`MemTable::Add` 里有一条断言：`assert(type != kTypeRangeDeletion || allow_concurrent)`，即范围删除必须允许并发插入。

### 校验与保护字节

若 `moptions_.protection_bytes_per_key` 非零，`Add` 在 value 之后留下相应字节的校验空间，`VerifyEntryChecksum` 在 `memtable_verify_per_key_checksum_on_seek` 打开时于每次查找校验该条记录。`protection_bytes_per_key` 的合法值是 0、1、2、4、8；0 表示不保护。

### Unref 与释放

`MemTable::Unref()` 递减引用计数；归零时若还没被标记为 immutable 或还没 flush 完成，会在析构链上做必要的清理（`arena_` 析构释放全部节点内存，`table_` 与 `range_del_table_` 由 `unique_ptr` 释放）。`MemTableListVersion` 自身也有引用计数，`MemTableList::Unref` 递减列表版本，归零后逐张 `Unref` 其持有的表。

## 一次操作里数据怎么变


### 一条 Put 的完整编码

假设 `Put("usr:42", "v1")` 拿到了序号 `S=1000`、类型 `kTypeValue=1`：

1. `key_size = 6`，`internal_key_size = 6 + 8 = 14`，`val_size = 2`，`protection_bytes_per_key = 0`，于是 `encoded_len = VarintLength(14)=1 + 14 + VarintLength(2)=1 + 2 + 0 = 18` 字节。
2. `table_`（是 `table_` 而非 `range_del_table_`，因为 type 不是 `kTypeRangeDeletion`）调 `Allocate(18, &buf)` 从 arena 里拿一段节点空间。
3. 依次写入：`[0x0e]`（varint 14）→ `[u s r : 4 2]`（6 字节 user key）→ `PackSequenceAndType(1000, kTypeValue)` 的 8 字节小端 → `[0x02]` → `[v 1]` → 无 checksum。
4. 跳表按 internal key 插入：先比 user key，相等时再比序号（降序）与类型。同一 user key 的新版本序号更大，所以排在这个 key 的其他版本**前面**。
5. 插入成功后：`num_entries_++`、`data_size_ += 18`。

### 同一个 key 再写一次会怎样

`Put("usr:42", "v2")` 拿到 `S=1001`。它的内部键是 `"usr:42" + PackSequenceAndType(1001, kTypeValue)`。由于比较器对同 user key 按序号降序，这个新节点会插到 `S=1000` 那个版本之前。读者拿到快照 `seq=1000` 时，`LookupKey = "usr:42" + 1000 + kValueTypeForSeek`，`FindGreaterOrEqual` 定位到第一个 >= LookupKey 的节点——正好是 `S=1000` 的版本，于是读到 `v1`；快照 `seq=1001` 则读到 `v2`。**多版本共存在跳表里，隔离由查找起点决定**。

### 封存与刷盘时的变化

当 `ShouldFlushNow()` 为真，`UpdateFlushState()` 把 `flush_state_` 从 `FLUSH_NOT_REQUESTED` 用 CAS 改为 `FLUSH_REQUESTED`。之后后台线程把 active MemTable 调 `MarkImmutable()`（`is_immutable_` 变 true），通过 `MemTableList::Add` 加进 immutable 列表，并安装一个新的 active MemTable。刷盘线程 `PickMemtablesToFlush` 选出不可变表，`FlushJob` 里用 `MemTableIterator` 顺序遍历它们写入 L0 SST；`InstallMemtableFlushResults` 把结果安装到 Version，随后不可变表从列表中移除，最后一个 `Unref` 释放 arena 内存。

### 读线程拿 SuperVersion 时的变化

读线程进入 DB 时拿到当前 `SuperVersion`（含 active 指针与 immutable 列表版本），并对 active memtable 和 `MemTableListVersion` 各 `Ref` 一次。之后即使后台把 active 封存、把某张不可变表 flush 掉并释放，只要读线程还拿着旧 SuperVersion，它看到的仍然是原来那几张表——直到它 `Unref` 旧版本，最后一个引用者负责释放。

### 删除与范围删除在 MemTable 里留下什么

`Delete("usr:42")` 拿到序号 1002、类型 `kTypeDeletion=0`：`internal_key_size = 6 + 8 = 14`，`val_size = 0`，编码为 `[0x0e]["usr:42"][Packed(1002, kTypeDeletion)]` 加一个 varint 0 的 value 长度。它和 Put 一样作为节点插入 `table_`，不修改、不删除任何旧版本；读路径遇到这个墓碑就返回 NotFound 并记下 `seq`，把它当作该 key 在快照下的最终结果。

`DeleteRange("a", "z")` 不进 `table_`，而是写进 `range_del_table_`，记录里带起止两个 key 与序号。读 `Get("m")` 时先查主表没有命中，再查 `range_del_table_`：若存在一个序号不超过快照的范围墓碑覆盖了该 user key，就判定 NotFound 并记下 `seq`。旧版本随后在 compaction 时随墓碑一起被丢弃。

## 边界与常见误解


1. **「MemTable 是一棵全程持锁的树」——不是。** 跳表的插入需要外部互斥（`allow_concurrent_memtable_write` 打开时改由无锁的 `InsertKeyConcurrently` 经 CAS 发布），读路径完全无锁，只要求跳表在读取期间不被销毁。
2. **「同一 user key 在 MemTable 里只保留最新版本」——不是。** 多个版本都留在跳表中，按 `(user key 升序, sequence 降序)` 排序；读时由 `LookupKey` 的序号决定从哪个版本开始。版本清理发生在 compaction。
3. **「写了就会被立刻 flush」——不是。** `UpdateFlushState` 只是把状态置为 `FLUSH_REQUESTED`，实际封存与建 SST 由后台线程完成；期间写入继续进同一个 active 表。
4. **「范围删除和普通删除放在同一张表」——不是。** `kTypeRangeDeletion` 强制进 `range_del_table_`，且注释断言它必须走并发插入路径——因为 `AddLogicallyRedundantRangeTombstone` 也可能在读路径上往这张表插墓碑。
5. **「MemTable 可以被拷贝或移动」——不能。** 拷贝构造、赋值、移动构造、移动赋值都被 `= delete`；它的身份绑定在 arena 与跳表的内存地址上，引用计数保护的是同一份对象。

6. **「read 时拿到的 MemTable 指针可以随意保存」——不行。** 必须持有 `SuperVersion` 或已 `Ref`，否则后台刷盘释放 arena 后指针悬空；`MemTableListVersion` 与 `SuperVersion` 的存在就是为了约束这个生命周期。
7. **「`write_buffer_size` 限制的是 value 总字节」——不完全。** `ShouldFlushNow` 看的是包括跳表节点、arena 浪费与元数据在内的近似内存占用，不是简单累加 user value。

## 关键取舍


**源码事实：** `db/memtable.h`注释明确 active/immutable memtable 划分与 `MemTableList` 持 `ReadOnlyMemTable` 列表，规定引用计数规则。`memtable/skiplist.h`「Thread safety」段声明写需外部同步、读无内部锁，不变式是「Allocated nodes are never deleted until the SkipList is destroyed」与「contents of a Node except for the next/prev pointers are immutable after the Node has been linked」。构造函数默认 `max_height = 12, branching_factor = 4`。`db/memtable.cc`  `MemTable::Add` 按 `key_size + 8` 编码内键，说明 range deletion table 强制用 SkipList 支持并发插入，向 prefix bloom 添加 key。

**架构推论：** 「节点永不删除、只增不改」把并发控制简化为发布顺序问题——**用内存换锁，符合 LSM 的 append-only 气质**。

**架构推论：** 「只读接口与可写接口分离」让 immutable memtable 可以自定义实现（如直接注入的 SST-backed 只读表）——**接口分层带来实现可替换性**。

**架构推论：** 「内键内嵌 sequence」让同一个跳表天然支持多版本与快照，不需要额外的版本链——**MVCC 是排序规则的副产品**。

**架构推论：** 「两种插入路径」是对写线程组的适配：单写者简单、多写者并行，代价是两个代码路径都要维护。

**而有一处主核明显更强：「页面级的统一缓冲池」。** RocksDB 的 memtable 是写专用结构，刷盘后数据进入 SST 由 block cache 单独缓存，**写缓冲与读缓存是两套机制**。主核的 `storage/pager.c` 用统一 buffer pool 管理所有页（无论来自 heap、btree 还是 index），配合 `pager_frame.c` 的 pin/unpin 与 `pg_locks`-风格锁表——**「一个统一的页缓存」让内存预算与淘汰策略只有一个决策点**。对 agent 工程而言，**「写入缓冲和读取缓存要不要统一」是架构早期就要定的问题**。

对 agent 工程最直接的价值有五条。其一，**「不可变发布 + 单向指针」**：agent 的共享状态更新可用 copy-on-write 发布，读侧无锁。其二，**「读写接口分离」**：agent 的记忆写入者与查询者用不同接口。其三，**「版本号内嵌到排序键」**：agent 的事件日志要按 (key, version) 排序。其四，**「引用计数贯穿生命周期」**：agent 的长任务持有对象要显式 pin。其五，**「内存预算要统一决策点」**：不要写缓冲与读缓存各管各的。

### 为什么是跳表而不是 B+ 树

跳表插入只需要在新节点上写几个指针，不需要分裂页、也不需要在页内搬移数据，因此可以做成「节点发布即不可变」的无锁读结构；写线程之间通过 CAS 协调高层指针。代价是每个节点多出若干指针、空间放大，且查找是均摊 O(log n) 而非 B+ 树的常数更小高度。LSM 的写路径以内存追加为主，所以这个交换是划算的。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `db/memtable.h` | `MemTable` | 可写内存表 |
| `db/memtable.h` | `MemTableList` | immutable memtable 列表 |
| `db/memtable.h` | `MemTableListVersion` | 版本化的只读视图 |
| `memtable/skiplist.h` | `SkipList` | 有序索引（默认高 12、分支 4） |
| `memtable/skiplist.h` | `Insert` | 发布节点（release-store） |
| `memtable/skiplist.h` | `FindGreaterOrEqual` / `FindLessThan` / `FindLast` | 无锁查找与定位 |

### 相关文件

- `db/memtable.h`：`MemTable`、`ReadOnlyMemTable`、`MemTableList`、`MemTableListVersion`、`MemTablePostProcessInfo` 的声明；`KeyComparator`。
- `db/memtable.cc`：`MemTable::Add`、`Get`、`NewIterator`、`UpdateFlushState`、`ShouldFlushNow`、`Ref`/`Unref`。
- `memtable/skiplist.h`：`SkipList` 与 `InlineSkipList` 的实现、`Thread safety` 注释段。
- `memtable/memtablerep.h`、`memtable/skiplistrep.cc`：`MemTableRep` 抽象与 `SkipListRep` 工厂。
- `db/memtable_list.cc`：`MemTableList` 的 `Add`、`PickMemtablesToFlush`、`InstallMemtableFlushResults`。
- `db/flush_job.cc`：`FlushJob::WriteLevel0Table` 用 `NewIterator` 把 immutable MemTable 写成 SST。

### 符号位置

- `MemTable::Add`、`MemTable::Get`、`MemTable::NewIterator`、`MemTable::UpdateFlushState`、`MemTable::ShouldFlushNow`：`db/memtable.cc`
- `MemTable`、`ReadOnlyMemTable`、`MemTableList`、`MemTableListVersion`、`MemTablePostProcessInfo`：`db/memtable.h`
- `MemTableList::PickMemtablesToFlush`、`InstallMemtableFlushResults`：`db/memtable_list.cc`
- `SkipList::Insert`、`FindGreaterOrEqual`、`SkipList::Iterator`：`memtable/skiplist.h`

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [SkipList 源码：memtable/skiplist.h](https://github.com/facebook/rocksdb/blob/main/memtable/skiplist.h)
- [RocksDB Wiki: MemTable](https://github.com/facebook/rocksdb/wiki/MemTable)
- [LevelDB 实现解析：SkipList](https://github.com/google/leveldb/blob/main/db/skiplist.h)

- [RocksDB Wiki：MemTable 与写缓冲](https://github.com/facebook/rocksdb/wiki/MemTable)
- [RocksDB Wiki：基本操作与 memtable 刷盘](https://github.com/facebook/rocksdb/wiki/Basic-Operations)
- [SkipList 源码（memtable/skiplist.h）](https://github.com/facebook/rocksdb/blob/main/memtable/skiplist.h)

- [RocksDB Wiki：MemTable（含 InlineSkipList 说明）](https://github.com/facebook/rocksdb/wiki/MemTable)
- [SkipList 源码](https://github.com/facebook/rocksdb/blob/main/memtable/skiplist.h)
- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)

## 与主核 / AI 的关系

RocksDB 的 memtable 与主核（多模态数据库内核 `engine/db/`）的 `storage/pager.c` + `index/btree.c` 在「**内存中如何组织待落盘的有序数据**」这个问题上给出两种截然不同的答案。

**「跳表 vs B+ 树」是最根本的差异。** RocksDB 的 `SkipList` 是 append-only 的链表式结构，节点永不删除；主核的 `index/btree.c` 是可原地修改的 B+ 树，配合 `btree_page.c` 的分裂/合并与 `pager.c` 的页面置换。**LSM 把随机写变成顺序追加，B+ 树把随机写限制在页内**——**前者优化写吞吐，后者优化点查与范围查询的确定性延迟**。

**「immutable memtable 刷盘 vs B+ 树页面回写」是第二种差异。** RocksDB 的 `FlushJob::WriteLevel0Table` 把整个 memtable 一次性写成 SST；主核通过 pager 的脏页标记与 checkpoint 做增量回写。**「整批 immutable 刷盘」让 I/O 顺序化，「逐页回写」让 I/O 更均匀但更随机**。

**「sequence 内嵌排序键 vs MVCC 版本链」是第三种差异。** RocksDB 把版本信息编码进内键尾部 8 字节；主核的 `txn/mvcc.c` 用显式的版本链与 `xmin/xmax` 判断可见性。**前者让多版本成为索引的内生性质，后者让版本信息可读可查**。

**「无锁读 + 引用计数 vs latch/lock 规则」是第四种差异。** RocksDB 的 skiplist 读无锁、靠引用计数保护生命周期；主核的 `common/latch.c` 强制入口成对 `latch_lock()` / `latch_unlock()`，锁状态可通过 `lockstat.c` 观测——**主核在可观测性上更强**。

**而有一处主核明显更强：「内存状态可查询」。** 主核有 `pg_stat_activity`-风格的锁等待视图（对应 `common/lockstat.c`）与页面状态表；RocksDB 的 memtable 大小、条目数虽有 statistics，但**缺少统一的「当前哪个 memtable 处于什么状态、被谁 pin 住」的系统视图**。

对 agent 工程最直接的价值有五条。其一，**「不可变发布 + 单向指针」**：agent 的共享状态更新可用 copy-on-write 发布。其二，**「读写接口分离」**：agent 的记忆写入者与查询者用不同接口。其三，**「版本号内嵌到排序键」**：事件日志按 (key, version) 排序。其四，**「引用计数贯穿生命周期」**：长任务持有对象要显式 pin。其五，**「内存状态可查询」**：agent 运行时要能回答「哪个缓冲被谁占用」。
