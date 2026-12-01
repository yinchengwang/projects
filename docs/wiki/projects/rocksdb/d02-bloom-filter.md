---
project: rocksdb
feature: bloom-filter
title: Bloom/Ribbon 过滤器与块级剪枝
page_type: feature
schema_version: 1
refs:
  - path: include/rocksdb/filter_policy.h
    symbols: [FilterPolicy, GetBuilderWithContext, CreateFromString]
  - path: table/block_based/filter_policy.cc
    symbols: [BloomFilterPolicy, NewBloomFilterPolicy, GetBuilderWithContext]
  - path: table/block_based/full_filter_block.cc
    symbols: [FullFilterBlockReader, KeyMayMatch, PrefixMayMatch]
---

## 一句话职责

为 SST 的 key 集合生成位图过滤器，让点查在读索引和前先被否掉，从而省下绝大部分无效 I/O。

## 机制是什么

**LSM 的读放大主要来自「查一个 key 要看很多层很多文件」**。Bloom filter 的价值就是**在真正读 SST 块之前，用一个几字节的位图判断「这个 key 一定不在」**——假阳性允许，假阴性不允许。

**`FilterPolicy` 是策略抽象**（`include/rocksdb/filter_policy.h`（第 101 行）），继承 `Customizable`。它的注释（第 96–99 行）说明：决定在 SST 中生成哪种过滤器以及在什么条件下生成；用户可实现自定义策略，并根据 `GetBuilderWithContext` 收到的上下文决定委派给哪个内建策略。**关键接口是 `GetBuilderWithContext(const FilterBuildingContext&)` 与 `CompatibilityName()`**——前者按上下文选择构造器，后者决定这个过滤器文件能否被哪个策略读回。

**「read-compatible family」概念**：`CompatibilityName()` 是纯虚函数（注释说明）：内建的 Bloom 与 Ribbon 属于同一个可读家族，family 共享一个兼容名，而家族内的具体品种有各自的 `Name()`。**这让新建过滤器与读取过滤器可以分属不同品种，但仍有兼容性保证**。

**过滤器是文件级还是块级？RocksDB 三种都有**：full filter block（整文件一个过滤器）、partitioned filter block（大文件切成多段过滤块）、以及遗留的 block-based filter。默认 full filter。**`FullFilterBlockReader::KeyMayMatch` 是「整文件级剪枝」的入口**。

## 怎么实现的

**构造侧：`NewBloomFilterPolicy(bits_per_key, use_block_based_builder)`（`table/block_based/filter_policy.cc`（第 1833 行））**返回 `BloomFilterPolicy` 实例。`BloomFilterPolicy::GetBuilderWithContext`（第 1494 行）根据上下文决定返回哪个 bits builder——现代版本默认返回 `FastLocalBloomBitsBuilder`（第 365 行，基于 XXH3 哈希），也可返回遗留的 `LegacyBloomBitsBuilder`（第 1087 行）或 Ribbon 系列（`Standard128RibbonBitsBuilder`，第 662 行）。**「同一策略按上下文产出不同过滤器」是策略与实现分离的体现**。

**工厂与序列化**：`FilterPolicy::CreateFromString` 让过滤器可以通过字符串配置（`"bloomfilter:4"` 之类）创建；`BloomFilterPolicy::kClassName()` 返回 `"bloomfilter"`，`kNickName()` 返回 `"rocksdb.BloomFilter"`——**nickname 是配置兼容层，让旧配置名仍可解析**。

**查询侧：`FullFilterBlockReader::KeyMayMatch`（`full_filter_block.cc`（第 94 行））**很简单却关键：

1. `if (!whole_key_filtering()) return true;` —— 若未启用整键过滤，视为「可能存在」，不做剪枝；
2. 否则调用 `MayMatch(key, ...)`；
3. `MayMatch` 先 `GetOrReadFilterBlock` 取出（可能从 block cache 命中）的 `ParsedFullFilterBlock`；
4. 若读取失败 `return true`（**失败必须放行，绝不能因过滤器出错而漏读数据**）；
5. 取 `filter_bits_reader`，命中则 `PERF_COUNTER_ADD(bloom_sst_hit_count, 1)` 并返回 true，否则 `bloom_sst_miss_count` 返回 false。

**「失败即放行」是这里最重要的正确性纪律**：过滤器是纯优化，任何读取/解析错误都必须退化为「可能存在」，否则会变成数据丢失。

**`PrefixMayMatch`（第 132 行）** 用前缀而非整键：配合 `prefix_extractor`，在 prefix seek 场景剪枝。**注意它不检查 `whole_key_filtering()`**，因为前缀过滤是独立开关。

**`FullFilterBlockReader::Create`（第 105 行）** 支持 prefetch/pin/use_cache 三种组合：`assert(!pin || prefetch)` 强制「要 pin 必须先 prefetch」；`use_cache && !pin` 时把 filter_block 重置（不持有引用）。**「缓存持有策略显式建模」避免长生命周期 pin 占满 cache**。

## 关键取舍

**源码事实：** `include/rocksdb/filter_policy.h`（约 200 行）第 96–99 行注释说明 `FilterPolicy` 决定生成何种过滤器，第 101 行 `class FilterPolicy : public Customizable`，第 24–30 行注释解释 `CompatibilityName()` 是纯虚且供兼容家族共享兼容名，第 34–43 行 `CreateFromString` 支持 `"bloomfilter:[bits_per_key]"` 字符串配置。`table/block_based/filter_policy.cc` 第 365 行 `FastLocalBloomBitsBuilder`、第 662 行 `Standard128RibbonBitsBuilder`、第 1087 行 `LegacyBloomBitsBuilder`、第 1491 行 `BloomFilterPolicy::BloomFilterPolicy(double bits_per_key)`、第 1494 行 `GetBuilderWithContext`、第 1833 行 `NewBloomFilterPolicy`，并有 `kClassName()` 返回 `"bloomfilter"` 与 `kNickName()` 返回 `"rocksdb.BloomFilter"`。`table/block_based/full_filter_block.cc`（256 行）第 94 行 `KeyMayMatch` 在 `!whole_key_filtering()` 时直接 `return true`，第 139 行 `MayMatch` 在读取失败时 `return true` 并用 `PERF_COUNTER_ADD(bloom_sst_hit_count/miss_count)` 计数，第 105 行 `Create` 断言 `!pin || prefetch`。

**架构推论：** 「失败即放行」把过滤器定义为纯优化，**正确性不依赖它，性能依赖它**——这个方向一旦反过来就是数据丢失。

**架构推论：** 「CompatibilityName 家族」让格式演进不必强制重建所有 SST，**兼容性是显式的格式属性而非约定**。

**架构推论：** 「按上下文选择构造器」让同一策略能适配不同文件规模（full vs partitioned），**策略接口承接了形状决策**。

**架构推论：** 「命中/未命中计数器」把优化效果变成可观测指标，**没有指标就无法判断过滤器是否值得**。

**而有一处主核明显更强：「约束与统计的可查询性」。** 主核 catalog 里索引/约束的存在性、有效性（`pg_index` 风格）与使用统计都可查询；RocksDB 的过滤器虽被配置在 `BlockBasedTableOptions` 中，**但「这个 SST 用的哪种过滤器、误判率多少」缺少统一系统视图**。对 agent 工程而言，**优化开关必须伴随效果指标与可查询状态**。

对 agent 工程最直接的价值有五条。其一，**「失败退化为正确路径」**：缓存/索引等加速结构出错必须回落到慢但正确的路径。其二，**「单边错误可接受」**：允许假阳性、禁止假阴性。其三，**「兼容性显式声明」**：格式家族用显式兼容名。其四，**「按上下文选实现」**：同一策略适配不同规模。其五，**「优化要有指标」**：命中/未命中计数不可或缺。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/rocksdb/filter_policy.h` | `FilterPolicy` | 过滤器策略抽象（继承 Customizable） |
| `include/rocksdb/filter_policy.h` | `GetBuilderWithContext` | 按上下文选择构造器 |
| `include/rocksdb/filter_policy.h` | `CreateFromString` | 字符串配置创建策略 |
| `table/block_based/filter_policy.cc` | `BloomFilterPolicy` | 内建 Bloom 策略 |
| `table/block_based/filter_policy.cc` | `NewBloomFilterPolicy` | 工厂函数 |
| `table/block_based/full_filter_block.cc` | `FullFilterBlockReader` | 整文件过滤块读取器 |
| `table/block_based/full_filter_block.cc` | `KeyMayMatch` | 块级剪枝入口 |
| `table/block_based/full_filter_block.cc` | `PrefixMayMatch` | 前缀剪枝 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [FilterPolicy 源码：include/rocksdb/filter_policy.h](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/filter_policy.h)
- [RocksDB Wiki: Bloom Filter](https://github.com/facebook/rocksdb/wiki/RocksDB-Bloom-Filter)
- [Bloom Filter 原始论文](https://en.wikipedia.org/wiki/Bloom_filter)

## 与主核 / AI 的关系

RocksDB 的过滤器与主核（多模态数据库内核 `engine/db/`）的 `index/btree.c` 查找路径在「**如何在不必读数据前排除不存在的键**」上给出两种方案。

**「概率剪枝 vs 结构确定性」是根本差异。** RocksDB 用位图给出「一定不在 / 可能存在」的概率判断；主核的 B+ 树用内部页键范围做确定性排除。**前者省内存但可能多读，后者精确但需要维护树**。

**「失败即放行 vs 索引损坏即报错」是第二种差异。** RocksDB 的 `MayMatch` 在过滤块读取失败时 `return true`（退化为可能存在）；主核的索引页校验失败会返回明确错误并标记索引无效。**RocksDB 的过滤器是纯优化，主核的索引是正确性结构**——**两者对错误的容忍度必须不同**。

**「CompatibilityName 家族 vs 索引版本号」是第三种差异。** RocksDB 用显式的兼容家族名支持格式演进；主核在 catalog 中记录索引类型与版本。

**「命中/未命中计数 vs pg_stat 索引使用统计」是第四种差异。** RocksDB 用 `PERF_COUNTER_ADD(bloom_sst_hit_count)` 在进程内累加；主核可把索引使用统计纳入系统视图供查询——**后者可跨会话、可查询**。

**而有一处主核明显更强：「索引有效性与使用情况可查询」。** 主核能回答「这个索引是否有效、最近是否被使用、为何未被选中」（`EXPLAIN` + 索引状态）；RocksDB 的过滤器配置在 `BlockBasedTableOptions` 里，**「这个 SST 用哪种过滤器、误判率多少」缺少统一系统视图**。

对 agent 工程最直接的价值有五条。其一，**「失败退化为正确路径」**：加速结构出错要回落。其二，**「单边错误可接受」**：允许假阳性、禁止假阴性。其三，**「兼容性显式声明」**：格式家族用显式兼容名。其四，**「按上下文选实现」**：同一策略适配不同规模。其五，**「优化要有指标」**：命中/未命中计数不可或缺。
