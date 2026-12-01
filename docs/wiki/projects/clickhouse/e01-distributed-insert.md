---
project: clickhouse
feature: distributed-insert
title: 分布式写入的分片选择与异步目录队列
page_type: feature
schema_version: 1
refs:
  - path: src/Storages/Distributed/DistributedSink.h
    symbols: [DistributedSink, splitBlock, writeSync, writeAsync]
  - path: src/Storages/Distributed/DistributedSink.cpp
    symbols: [consume, writeSplitAsync, createSelector, insert_shard_id]
---


## 一句话职责

把一条 `INSERT` 的每个 Block 按分片键切分（或不切分）后同步/异步送到远端分片；异步时先落本地目录，再由后台线程逐目录发送。

## 机制是什么

ClickHouse 的 `Distributed` 表不是「远程表的代理」这么简单。它是**一条把数据搬去别处的水管**，而这条水管有两套完全不同的工作模式，`DistributedSink` 的头注释把差别写在最前面：

> If `insert_sync_` is true, the write is synchronous. Uses `insert_timeout_` if it is not zero.
> Otherwise, the write is asynchronous - the data is first written to the local filesystem, and then sent to the remote servers.
> If the Distributed table uses more than one shard, then in order to support the write, when creating the table, an additional parameter must be specified for ENGINE - the sharding key.
> Sharding key is an arbitrary expression from the columns. For example, `rand()` or `UserID`.
> When writing, the data block is split by the remainder of the division of the sharding key by the total weight of the shards, and the resulting blocks are written in a compressed Native format in separate directories for sending.
> For each destination address (each directory with data to send), a separate thread is created in StorageDistributed, which monitors the directory and sends data.

这段注释里塞了四个机制：

1. **同步 vs 异步**：同步模式用 `insert_timeout`，超时就报错；异步模式先落盘再发，**写入调用方不必等网络**。
2. **分片键决定切分**：`sharding_key % total_weight_of_shards`，即**按权重取模**。
3. **每分片一个目录**，块按 Native 格式写成压缩文件。
4. **每目录一个线程**，后台持续扫描并发送。

**第四条是这个机制的关键设计。** 异步模式下，「发送」不是一次 RPC 而是**一个持久化的队列**：数据已经落在本地磁盘上，发送线程反复尝试直到成功。这意味着**进程崩溃不会丢数据**（数据还在目录里），也意味着**网络抖动只影响延迟、不影响持久性**。这是「把队列放进文件系统」的经典做法——不需要外部队列系统就能获得至少一次投递。

**第二个要点是「随机分片」这个特例。** 当 `insert_distributed_one_random_shard` 打开且表没有分片键时，每个 Block 整个扔给一个随机分片——**不切分**。这个模式的语义是「我不在乎哪条数据去哪，只要均匀分布就行」。

**第三个要点是 `insert_shard_id` 这个手动覆盖。** 这是一个设置项，允许「只往某一个分片写」。源码里：

```cpp
if (settings[Setting::insert_shard_id])
{
    start = settings[Setting::insert_shard_id] - 1;
    end = settings[Setting::insert_shard_id];
}
```

**它是 1-based 而内部是 0-based**，所以有那个 `- 1`。这个设置的实际用途是「运维手动补齐某个分片的数据」或者「测试时定点写入」。

## 怎么实现的

**`consume` 是唯一的入口，它做的第一件事是延迟检查。**

```cpp
void DistributedSink::consume(Chunk & chunk)
{
    if (is_first_chunk)
    {
        /// A write to a local shard runs this sink in a nested pipeline that a `KILL` of the query does not cancel.
        auto query_status = context->getProcessListElementSafe();
        ...
        storage.delayInsertOrThrowIfNeeded([&] { return isCancelled() || (query_status && query_status->isKilled()); });
        is_first_chunk = false;
    }
    ...
}
```

**只在第一个块时检查**——这是「延迟插入」（`distributed_background_insert_sleep_time`）的语义：如果要延迟，整条 INSERT 一起延迟，而不是每块延迟一次。而且检查的回调会同时看「本次写入是否被取消」与「查询是否被 KILL」，这样延迟期间用户取消能立刻生效。**另外还有一层保护**：当这次写入是「往本地分片写」时，它跑在一个「`KILL` 不会取消」的嵌套管道里，所以代码额外从 `CurrentThread::tryGetQueryContext()` 兜底找回 query status。

**同步与异步的分叉在 `consume` 里只有一行。**

```cpp
if (insert_sync)
    writeSync(ordinary_block);
else
    writeAsync(ordinary_block);
```

`getHeader().cloneWithColumns(chunk.getColumns())` 先把 `Chunk` 转成 `Block`——因为下游 API 都基于 `Block`。

**`writeAsync` 有三条路径。**

```cpp
void DistributedSink::writeAsync(const Block & block)
{
    if (random_shard_insert)
    {
        writeAsyncImpl(block, storage.getRandomShardIndex(cluster->getShardsInfo()));
        ++inserted_blocks;
    }
    else
    {
        if (storage.getShardingKeyExpr() && (cluster->getShardsInfo().size() > 1))
        {
            writeSplitAsync(block);
            return;
        }
        writeAsyncImpl(block);
        ++inserted_blocks;
    }
}
```

注意 `writeSplitAsync` 分支**直接 return 而不 ++inserted_blocks**——因为切分之后每片各自计数，不在这里算一次块。另外 `cluster->getShardsInfo().size() > 1` 这个条件很重要：**只有一个分片时不需要切分**，即使配置了分片键。

**切分靠 `IColumn::Selector`。**

```cpp
IColumn::Selector DistributedSink::createSelector(const Block & source_block) const
{
    ...
    return StorageDistributed::createSelector(cluster, key_column);
}
```

`IColumn::Selector` 是列式引擎里「选择向量」的泛化——它不是一个行号数组，而是「这个 Block 的每一列该取哪些行、分给哪个分片」的映射。`splitBlock` 用它把 Block 拆成 `Blocks`：

```cpp
Blocks DistributedSink::splitBlock(const Block & block)
{
    auto selector = createSelector(block);
    Blocks split_blocks(num_shards);
    for (size_t shard_idx = 0; shard_idx < num_shards; ++shard_idx)
        split_blocks[shard_idx] = block.cloneEmpty();
    for (size_t col_idx = 0; col_idx < block.columns(); ++col_idx)
        for (size_t shard_idx = 0; shard_idx < num_shards; ++shard_idx)
            split_blocks[shard_idx].getByPosition(col_idx).column = std::move(split_columns[shard_idx][col_idx]);
    ...
}
```

**「先 `cloneEmpty` 再按列填充」的写法是列式切分的最优形状**：每列一次 `IColumn::cut`（连续区间拷贝或视图），而不是每行一次搬动。

**写入有两个下游：本地分片与远端分片。**

```cpp
void writeToLocal(const Cluster::ShardInfo & shard_info, const Block & block, size_t repeats);
void writeToShard(const Cluster::ShardInfo & shard_info, const Block & block, const std::vector<std::string> & dir_names);
```

`writeToLocal` 走「本地分片」的捷径——不出网络，直接建一个嵌套 pipeline 写进本机的目标表。`writeToShard` 走远端：先把块写进一个以目标地址命名的目录（`dir_names`），再由后台线程送出。**「本地分片快捷路径」是一个重要的性能与正确性优化**：本机写入不需要走 Native 序列化、不需要落临时文件、也不需要重试。

**并发是用线程池 + 就绪条件做的。**

```cpp
ThreadPool::Job runWritingJob(JobReplica & job, const Block & current_block, size_t num_shards);
void initWritingJobs(const Block & first_block, size_t start, size_t end);
void waitForJobs();
```

`initWritingJobs` 在第一个块到达时才启动写任务（因为分片结构此时才确定），`runWritingJob` 返回一个 `JobReplica` 的作业对象，`waitForJobs` 在 `onFinish` 时等全部结束。`cancelExecutors()` 的实现注释很重要：

> Cancels the executor of every writing job. Requires `execution_mutex` to be held: holding it is what proves no writing job is running, hence that the executors may be touched from this thread.
> An executor may only be touched by the thread that owns it, so a writing job acts on the cancellation flag itself rather than having another thread cancel it.

**「只有拥有者能碰 executor」这条纪律，让取消变成了「置标志、由拥有者自己检查」而不是「从外面强杀」。**

## 关键取舍

**源码事实：** `src/Storages/Distributed/DistributedSink.h`（172 行）第 30–37 行注释写明同步/异步两条路径、分片键取模、每分片一个目录、每目录一个线程；第 39 行 `class DistributedSink final : public SinkToStorage`；第 70 行 `void writeAsync(...)`、第 73 行 `Blocks splitBlock(...)`、第 77 行 `writeAsyncImpl(..., size_t shard_id = 0)`、第 89 行 `void writeSync(...)`。`src/Storages/Distributed/DistributedSink.cpp`（1092 行）第 218 行 `random_shard_insert = settings[Setting::insert_distributed_one_random_shard] && !storage.has_sharding_key;`，第 222 行 `void DistributedSink::consume(Chunk & chunk)`，第 236 行 `storage.delayInsertOrThrowIfNeeded(...)`，第 263–272 行 `writeAsync` 的三条分支，第 593–596 行 `insert_shard_id` 的 1-based 到 0-based 换算，第 779 行 `IColumn::Selector DistributedSink::createSelector`，第 791 行 `Blocks DistributedSink::splitBlock`，第 815 行 `void DistributedSink::writeSplitAsync`。

**架构推论：** **把「队列」放进文件系统，是最省依赖的持久化投递。** 异步模式下数据先落盘再发，发送线程反复重试；崩溃不丢、网络抖动不掉。代价是「目录会堆积」需要监控，以及「重复投递」需要去重（ClickHouse 用 `insert_deduplicate` 与块哈希解决）。

**架构推论：** **「每分片一个线程」把并发模型与拓扑绑定。** 好处是每个目标有独立的背压与重试节奏，不会互相阻塞；代价是分片数多时线程数线性增长，因此生产上更推荐异步模式（后台线程池比写入线程池大得多）。

**架构推论：** **列式切分必须「按列 cut」而不是「按行搬」。** `splitBlock` 的 `cloneEmpty` + 逐列赋值，本质是把 `Selector` 应用在每一列的连续内存上——这是列存相对行存的又一个结构性优势。

**架构推论：** **「只在第一个块检查延迟」是批处理语义的正确表达。** 若每块都检查，一条大 INSERT 会被切成许多段延迟，语义既不确定也不公平。

**架构推论：** **取消走「标志 + 拥有者轮询」而不是「外部强杀」。** 这条纪律避免了「executor 正在被使用却被另一个线程销毁」的经典竞态。

**而有一处主核明显更强：** ClickHouse 的分布式写入在**异步模式下是崩溃安全的**（数据已在本地目录里，重启后继续发）；主核 `engine/db/` **完全没有分布式层**，它的 WAL 只保证单机崩溃恢复。若主核要加分布式，`DistributedSink` 的「本地目录即队列 + 后台重试」是最小可行起点；但主核的 `wal.h` 已经在做另一件 ClickHouse 没做的事——**用 `WAL_MAGIC` + `WAL_FORMAT_VERSION` + `endian_marker` + `page_size` 四重校验来拒绝不兼容日志**，并把「宁可报 `E_CORRUPT` 也不敢猜」写成显式决策。这种「拒绝静默读错」的严格性，是分布式复制场景下更需要的品质。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Storages/Distributed/DistributedSink.h` | `DistributedSink` | 分布式写入的 sink，接在流水线末端 |
| `src/Storages/Distributed/DistributedSink.h` | `splitBlock` | 按 Selector 把一个 Block 切成每分片一个 Block |
| `src/Storages/Distributed/DistributedSink.h` | `writeSync` | 同步写入（带超时） |
| `src/Storages/Distributed/DistributedSink.h` | `writeAsync` | 异步写入：先落本地目录再后台发送 |
| `src/Storages/Distributed/DistributedSink.cpp` | `consume` | 写入入口：延迟检查 + 同步/异步分叉 |
| `src/Storages/Distributed/DistributedSink.cpp` | `writeSplitAsync` | 切分后逐分片写本地目录 |
| `src/Storages/Distributed/DistributedSink.cpp` | `createSelector` | 用分片键表达式生成行到分片的映射 |
| `src/Storages/Distributed/DistributedSink.cpp` | `insert_shard_id` | 手动指定单个分片（1-based 转 0-based） |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [Distributed 引擎文档](https://clickhouse.com/docs/engines/table-engines/integrations/distributed)
- [分布式系统中的至少一次投递语义](https://en.wikipedia.org/wiki/Delivery_semantics)
- [CAP 定理（Gilbert & Lynch, 2002）](https://dl.acm.org/doi/10.1145/564585.564601)

## 与主核 / AI 的关系

分布式写入是主核 `engine/db/` **目前完全没有的一层**——它的所有代码都假设「只有一个进程、一个数据库文件」。

**其一，持久化队列 vs 无队列。** ClickHouse 的异步写入先把 Block 写进本地目录（`writeToShard` 接 `dir_names`），由每个分片专属的后台线程持续发送；主核 `wal.c` / `wal_group.c` 只有**单机组提交**，没有「待发送目录」这个中间态。崩溃时，ClickHouse 的分布式写入**数据还在本地目录里**，重启后继续；主核崩溃后只能靠 WAL 恢复到本机状态。

**其二，切分方式。** ClickHouse 用 `IColumn::Selector` 对列做向量化切分（`splitBlock` 里先 `cloneEmpty` 再逐列填）；主核 `storage/batch.h` 的 `AmBatchCol` 是「一列一个紧凑数组」的批式布局，但它**没有选择向量抽象**——`exec_batch.h` 里有 `u16 *sel`（选择向量），那是「WHERE 的行筛选」，不是「按目标分发」。若主核要做分片写入，第一件事是给批加一个 `Selector` 到「多个目标批」的切分操作。

**其三，错误与重试。** ClickHouse 把「网络错误」和「磁盘错误」分开处理：异步模式下网络错误只是重试，数据已在本地；主核的 WAL 文件头把不兼容当成 `E_CORRUPT` 并明确拒绝猜测——**这种「宁可报错也不静默读错」的风格，在跨节点复制时尤其重要**，因为一个节点读错会把错误数据复制到所有副本。

**其四，取消的纪律。** ClickHouse 的 `cancelExecutors()` 注释要求「必须持有 `execution_mutex`」，理由是「持有它就证明没有写任务在跑，因此才能从本线程碰 executor」。主核的并发纪律写在分层铁律里（`latch_lock()` / `latch_unlock()` 成对、`xid` 显式传参），**但同样没有「跨线程取消后台任务」的场景**。

**其五，单机快捷路径。** ClickHouse 的 `writeToLocal` 让「写到本机的分片」走嵌套 pipeline，不出网络；主核根本不分本地/远端。这是分布式系统里一个极实用的优化——**本机分片不该付出网络代价**。

对 agent 工程有五条直接可用的启示。

**其一，「文件系统就是队列」。** 异步投递先把数据落盘再后台发送，是最少依赖的持久化方式；agent 的工具调用、事件上报都该先落磁盘再异步发。

**其二，「只在批次开始检查一次」是批处理语义。** 延迟、限流、配额这类检查若每块都做，会把一条任务切成不确定的多段。

**其三，「按列切分」比「按行拷贝」高效。** 任何列式/向量化数据结构，分发时都应保持「连续内存块」的形状。

**其四，「取消 = 置标志 + 拥有者轮询」。** 不要从外部强杀一个正在跑的任务；让它自己在安全点检查标志。

**其五，「失败重试」的前提是「数据已持久化」。** 只有先把数据落到稳定存储，重试才是安全的；agent 的联网调用若在重试前没有持久化请求体，就可能重复扣费或丢请求。
