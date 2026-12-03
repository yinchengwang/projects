---
project: kuzu
feature: disk-array-buffer
title: DiskArray 分页数组与缓冲池淘汰
page_type: feature
schema_version: 1
refs:
  - path: src/include/storage/disk_array.h
    symbols: [DiskArray, DiskArrayHeader, PIP, NUM_PAGE_IDXS_PER_PIP, PIPUpdates]
  - path: src/storage/disk_array.cpp
    symbols: [PageStorageInfo, getAPIdxAndOffsetInAP, updateLastPageOnDisk]
  - path: src/include/storage/buffer_manager/buffer_manager.h
    symbols: [BufferManager, EvictionQueue, EvictionCandidate, BATCH_SIZE]
  - path: src/storage/buffer_manager/buffer_manager.cpp
    symbols: [EvictionQueue, verifySizeParams]
---
## 一句话职责

用头页/PIP/数组页三级索引把数组存进文件，并在缓冲池里用 Marked/Unlocked 状态给淘汰候选第二次机会。

## 机制是什么

`DiskArray` 是 Kùzu 所有磁盘结构的底座。`src/include/storage/disk_array.h` 开头有 20 行注释把结构讲得很清楚：数组拆成「稳定的头页 + 若干 PIP（Page Indices Page）+ 数组页」；头页固定在文件的预分配位置，存 `firstPIPPageIdx`；每个 PIP 存一组数组页的物理页号，以及下一个 PIP 的页号（用 `ShadowUtils::NULL_PAGE_IDX` 表示结束）。一个文件里可以放多个 DiskArray，只要各自占用不同的稳定头页。

`DiskArrayHeader` 只有三个字段：`numElements`、`firstPIPPageIdx`、`_padding`，并用 `static_assert(std::has_unique_object_representations_v<DiskArrayHeader>)` 保证序列化稳定。`PIP` 大小恰好等于 `KUZU_PAGE_SIZE`：`nextPipPageIdx` 加一个 `pageIdxs[NUM_PAGE_IDXS_PER_PIP]` 数组，`NUM_PAGE_IDXS_PER_PIP = (KUZU_PAGE_SIZE - sizeof(page_idx_t)) / sizeof(page_idx_t)`。

`PIPUpdates` 反映事务语义：「PIPs are only appended to, the only existing PIP which may be modified is the last one」——所以单独跟踪 `updatedLastPIP`，新增的放 `newPIPs`。注释里专门澄清缩写：pipIdx 是逻辑第几个 PIP，pipPageIdx 是物理页号，apIdx/apPageIdx 同理。

`BufferManager` 的淘汰用环形队列 `EvictionQueue`：每个内存页有一个候选槽，`BATCH_SIZE = 64`，容量按批大小对齐。`EvictionCandidate::isEvictable` 要求页状态是 `MARKED`，`isSecondChanceEvictable` 接受 `UNLOCKED`——这就是二次机会：第一次入队标记，若期间又被访问就升级为不可立即淘汰。

## 怎么实现的

从逻辑下标到物理页的映射在 `getAPIdxAndOffsetInAP`（`src/storage/disk_array.cpp`）：`apIdx = idx / info.numElementsPerPage`，`byteOffsetInAP = (idx % numElementsPerPage) * alignedElementSize`。`PageStorageInfo` 构造时取 `alignedElementSize = std::bit_ceil(elementSize)`、`numElementsPerPage = KUZU_PAGE_SIZE / alignedElementSize`，用 2 的幂对齐简化除法。

`DiskArrayInternal` 构造时从稳定头页读出 `firstPIPPageIdx`，然后沿着 `nextPipPageIdx` 链把所有 PIP 的 wrapper 读进 `pips` 向量。`updateLastPageOnDisk` 只在 `bypassShadowing` 时调用，用于把最后一页标记为已在磁盘上——注释说关闭 shadowing 时所有页都被当作已有页的更新。

`EvictionQueue::insert` 用 `compare_exchange_weak` 在原子候选槽上做无锁插入，游标按 `memory_order_relaxed` 前进；`next()` 每次推进 `BATCH_SIZE` 个槽并返回一个 span，`clear()` 用 `compare_exchange_strong` 把槽还原成 `EMPTY` 并递减 size。

`BufferManager` 构造时校验尺寸：缓冲池至少一个页；`maxDBSize` 至少 `2 * KUZU_PAGE_SIZE * StorageConstants::PAGE_GROUP_SIZE`（主数据文件和影子文件各一组页）；且 `maxDBSize` 必须是 2 的幂——`(maxDBSize & (maxDBSize - 1)) != 0` 就抛异常。非只读且非内存库时，还会为 spill 路径创建 `Spiller`。

## 关键取舍

**源码事实：** `PIP` 有 `static_assert(sizeof(PIP) == KUZU_PAGE_SIZE)`；`PIPUpdates` 注释写明只有最后一个 PIP 可能被修改；`EvictionQueue::BATCH_SIZE` 是 64，容量按批对齐；`maxDBSize` 必须是 2 的幂。

**架构推论：** 头页固定 + PIP 链让数组可增长而不搬动根位置，代价是随机访问要遍历 PIP 链；`pips` 向量在打开时一次性加载，把遍历成本从每次访问移到开库时。

**架构推论：** 二次机会淘汰让最近访问的页多活一轮，避免精确的 LRU 锁竞争；`compare_exchange` 的宽松内存序说明这里允许偶发失败，正确性由后续重试保证。

**架构推论：** 尺寸必须是 2 的幂、至少两组页，是为了用位运算定位页组并留影子文件空间——这些约束被放在构造函数里尽早失败。

**而有一处主核明显更强：`engine/db/` 用 `page_fragmentation()`、`pager_free_count()` 把空闲页与碎片做成可查询函数，agent 能诊断空间退化；Kùzu 的 `FreeSpaceManager`/`EvictionQueue` 状态只在 C++ 对象里，外部看不到缓冲池命中与淘汰情况。** Kùzu 的增益是无锁淘汰与页级影子机制，主核的增益是空间状态可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/storage/disk_array.h` | `DiskArray` / `PIP` | 头页-PIP-数组页三级索引 |
| `src/storage/disk_array.cpp` | `getAPIdxAndOffsetInAP` | 下标到物理页映射 |
| `src/include/storage/buffer_manager/buffer_manager.h` | `EvictionQueue` | 环形淘汰队列 |
| `src/include/storage/shadow_file.h` | `ShadowFile` | 影子页映射 |

## 参考

- [Kùzu 源码：disk_array.h](https://github.com/kuzudb/kuzu/blob/master/src/include/storage/disk_array.h)
- [Kùzu 存储架构文档](https://docs.kuzudb.com/)
- [数据库系统概念：缓冲池管理](https://www-db.stanford.edu/~ullman/dscb.html)

## 与主核 / AI 的关系

对照 `engine/db/`：主核用 `page_fragmentation()`、`pager_free_count()` 把页碎片与空闲数做成可查询函数；Kùzu 用 DiskArray/PIP 管理页链、用带二次机会的 `EvictionQueue` 做无锁淘汰，但这些状态都不对外暴露。主核有一处明显更强：**空间可观测性**——agent 能查询空间退化并决定 VACUUM 或重组；Kùzu 的调用方只能信任内部启发式。

对 agent 工程的启示有五条。其一，**给可变结构一个固定根**：稳定头页让增长不搬根。其二，**把状态压缩成位运算友好的表示**：2 的幂对齐简化下标计算。其三，**淘汰用二次机会而非精确 LRU**：减少锁竞争。其四，**尺寸约束尽早失败**：构造函数里校验 2 的幂与最小空间。其五，**空间状态要可查询**：主核的 `page_fragmentation()` 提醒我们，agent 的诊断能力依赖底层暴露的状态面。
