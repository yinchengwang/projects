---
project: clickhouse
feature: merge-tree-parts
title: MergeTree 的 part 森林与分区块区间
page_type: feature
schema_version: 2
refs:
  - path: src/Storages/MergeTree/MergeTreeData.h
    symbols: [MergeTreeData, MutableDataPartsVector, tryLoadPartsToAttach, getDataPartsForInternalUsage]
  - path: src/Storages/MergeTree/MergeTreePartInfo.h
    symbols: [MergeTreePartInfo, min_block, max_block, level, mutation, getKind]
  - path: src/Storages/MergeTree/IMergeTreeDataPart.h
    symbols: [IMergeTreeDataPart, isZeroLevel, index_granularity_info, hasTrustworthyChecksums]
---

<figure class="wiki-viz" data-viz="clickhouse-a01-merge-tree-parts" data-kind="flow-chart" data-title="ClickHouse MergeTree 的 part 森林与分区块区间：不可变段、排序元组与可信校验和"></figure>

## 先讲个场景

### 场景一：一次 INSERT 新建一个 part

不改已有数据 —— 新建一个 part 目录。

### 场景二：part 不可变

所以读时不用加锁 —— 地基。

### 场景三：part 要回答两个问题

在哪个分区、覆盖哪段行号区间 —— 编码在 MergeTreePartInfo。

### 场景四：名字即契约

名字里塞进块区间 —— 恢复时称为第一手元数据。

### 场景五：MergeTree 是「不断合并的段」

名字就是机制 —— 段而不是 B 树的页。

### 场景六：块区间是为了判不相交

同分区 part 区间互不相交，行加起来就是表内容。

### 场景七：level 是防退化刹车

同级才合并 —— 局部规则。

### 场景八：名字带块区间，扫目录即可恢复

重启不必先读每个目录里的文件。

### 场景九：零级是刚 INSERT 的

isZeroLevel 判 min == max —— 一标志。

### 场景十：precommitted 是事务中间态

还没 rename —— 一状态。

### 场景十一：块号是插入序号

单调递增 —— 一性质。

### 场景十二：有序集合让合并成线性

区间窗口 —— 一好处。

## 一句话职责

定义「一张 MergeTree 表在磁盘上由什么组成」：一组**不可变的 part 目录**，每个 part 用名字里的块区间声明自己覆盖哪一段数据，整张表就是这些区间的有序集合。

## 机制是什么

ClickHouse 的核心存储引擎叫 MergeTree。它的名字就是它的机制：**数据以「树」的方式被组织成一串可以不断合并的段**，而不是像 B 树那样就地更新页。

一次 INSERT 不会去改任何已有数据，它新建一个 **part（数据部件）**——磁盘上的一个目录，里面是「每列一个压缩文件 + 每列一个标记文件」的三件套加上 `checksums.txt`、`columns.txt`、`primary.idx` 等元数据。**part 一旦落盘就不可变**，这是整个引擎的地基：因为不可变，读取时不需要加锁、不需要 MVCC 判断可见性、可以放心把列文件按需 mmap；因为不可变，「修改数据」只能通过「造一个新 part 替换旧 part」，这就自然长出了后台合并（a02）和变更重写（mutation）。

为了让「替换」能够正确地发生，每个 part 必须能精确回答两个问题：**我在哪个分区？我覆盖了哪一段行号区间？** 这个答案就编码在 `MergeTreePartInfo` 里：

- `partition_id`——分区标识（按分区键算出来的字符串，例如按月分区得到 `202611`）；
- `min_block` / `max_block`——插入时分配的块号区间（`Int64`）。**块号是单调递增的插入序号**，所以一个 part 覆盖 `[min_block, max_block]` 就等价于「它装了这段时间里写进来的数据」；
- `level`——合并层级。INSERT 产生 `level = 0` 的 part，两个 0 级 part 合并得到 1 级，依此类推；
- `mutation`——变更版本号。

源码把这件事的意图写得很直白（`MergeTreePartInfo.h` 开头注释）：**「Information about partition and the range of blocks contained in the part. Allows determining if parts are disjoint or one part fully contains the other.」** 也就是说，块区间的**唯一目的是判定「两个 part 是否互不相交」**。这个判定是整个引擎的正确性前提：只要同分区内所有 part 的块区间互不相交，那么「所有 part 的行加起来」就等于「表的内容」，不多不少。

而 `max_block` 与 `min_block` 相等时（`IMergeTreeDataPart.h` 的 `isZeroLevel()`：`return info.min_block == info.max_block;`），说明这个 part 从未参与合并——它是刚从 INSERT 出来的原始 part。合并的选择器正是靠这个「零级」标志识别「还没有被合并过的碎片」。

第三个字段是 `kind`：`MergeTreePartInfo::Kind` 有 `Regular` 与 `Patch` 两种。注释说 Patch 是「Created on lightweight updates. Contains only subset of columns updated in query and extra system columns」，即**轻量更新的补丁 part**，读时叠加到 Regular part 上才得到最新状态。这是一个相当少见的形态：它把「更新」做成「一个只放被改列的旁挂 part」，而不是重写整 part。

## 怎么实现的

**表的形态是一个有序集合，不是一个目录扫描结果。** `MergeTreeData` 里：

```cpp
struct LessDataPart;                                   // 比较器
using DataParts = std::set<DataPartPtr, LessDataPart>;  // 正式集合
using MutableDataParts = std::set<MutableDataPartPtr, LessDataPart>;
```

有序集合的关键在于**比较器不是按名字比字符串，而是按 `MergeTreePartInfo` 的元组**。`MergeTreePartInfo` 提供：

```cpp
[[nodiscard]] auto toTuple() const { return std::tie(kind, partition_id, min_block, max_block, level, mutation); }
auto operator<=>(const MergeTreePartInfo & rhs) const { return toTuple() <=> rhs.toTuple();}
```

`toTuple()` 的字段顺序就是排序优先级：**先分区、再起始块号、再结束块号、再层级、最后变更版本**。于是「哪些 part 相邻」是一次区间遍历就能回答的问题——合并器只需要在有序集合里取一个连续窗口，不需要做 O(n²) 的两两相交判定。这是把「数据的物理不相交性」直接编译进容器的比较序。

**名字即契约。** part 的名字由 `getPartNameAndCheckFormat(MergeTreeDataFormatVersion)` 生成，形如 `partition_id_min_block_max_block_level`（旧格式还带日期部分，另有 `getPartNameV0` / `getPartNameV1`）。名字里塞进块区间不是美观问题，而是**让「目录名」成为恢复时的第一手元数据**：重启后扫描磁盘即可重建整张表的内存索引，不必先读每个目录里的文件。`getPartNameAndCheckFormat` 这个名字里的 `AndCheckFormat` 说明它还承担格式校验——名字不合规的目录不会被当成 part。

**装载是并行的、分两阶段的。** `MergeTreeData` 的 `loadDataParts`（`MergeTreeData.cpp` 第 3805 行起）不是简单遍历目录，它先建一棵 `PartLoadingTreeNodes active_parts`，再用 `loadDataPartsFromDisk`（第 3699 行）在**装载线程池**上并行把所有 part 的元数据读出来。注释里出现 `ThreadPoolCallbackRunnerLocal` 与 `active_parts` 这两个名字，说明「装载 part 元数据」本身就是一个可并行的阶段——因为一个生产表可能有几十万个 part，串行装载会让启动变成分钟级。

**part 自己负责自我校验。** `IMergeTreeDataPart` 持有 `Checksums checksums`、`MergeTreeIndexGranularityInfo index_granularity_info`，并提供 `loadColumnsChecksumsIndexes(...)` 把 `checksums.txt`、`columns.txt`、索引读进内存。这里有一处很值得注意的设计：

```cpp
bool checksums_were_regenerated = false;
...
bool hasTrustworthyChecksums() const { return !checksums.empty() && !checksums_were_regenerated; }
```

也就是说校验和有两个维度：**「有没有」和「可不可信」**。曾经出现过 `checksums.txt` 缺失、只能从现有文件重新生成的情况——重新生成的校验和当然能和自己对上，但它**证明不了文件没有在崩溃时被截断**。所以代码把「重新生成过」标成一个独立布尔量，凡是依赖「校验和能担保这个文件完整」的路径都必须调 `hasTrustworthyChecksums()` 而不是直接看 `checksums.empty()`。这是把「证据的来源」当成一等信息记下来的典型做法。

**部分变更走 patch。** `tryLoadPartsToAttach`（`MergeTreeData.h` 第 964 行）负责 ATTACH 时把 `detached/` 里的目录重新载入；`getDataPartsForInternalUsage()`（第 835 行）返回一份给内部逻辑用的快照；`precommitted_parts` / `precommitted_parts_need_rename` 则是**事务式替换的中间态**——合并出的新 part 先落在 precommitted 集合里，等重命名完成才进正式集合。

## 关键取舍

**源码事实：** `src/Storages/MergeTree/MergeTreePartInfo.h`（251 行）的 `struct MergeTreePartInfo` 上写着「Information about partition and the range of blocks contained in the part. Allows determining if parts are disjoint or one part fully contains the other.」，字段是 `Int64 min_block = 0`、`Int64 max_block = 0`、`UInt32 level = 0`、`Int64 mutation = 0`，排序靠 `toTuple()` 把 `(kind, partition_id, min_block, max_block, level, mutation)` 组成元组再 `<=>`。`src/Storages/MergeTree/MergeTreeData.h`（2661 行）里 `using DataParts = std::set<DataPartPtr, LessDataPart>` 与 `data_parts_by_info` 索引并存。`src/Storages/MergeTree/IMergeTreeDataPart.h`（1105 行）里 `isZeroLevel()` 是 `info.min_block == info.max_block`，而 `hasTrustworthyChecksums()` 额外排除 `checksums_were_regenerated`。

**架构推论：** **「不可变 + 区间声明」比「可变 + 位置索引」更容易做并行。** 因为 part 不可变，读路径拿到一个 `DataPartPtr` 就等于拿到一份只读快照，不需要页级锁，也不需要判断「这一行现在还在不在」。代价是把复杂度全推给了写路径与后台。

**架构推论：** **把元数据编译进名字与比较器，是一种「零成本索引」。** `toTuple()` 的字段顺序决定了集合序，集合序又决定了合并选择器只需线性窗口扫描。**排序键就是访问路径**——这条纪律在列式存储里比在行式存储里更值钱，因为列存没有「堆表」这个兜底结构。

**架构推论：** **`level` 是防止合并退化的刹车。** 没有 level，一个长期运行的表会不断把小 part 合成大 part、再被新插入的小 part 包围，合并永远追不上。level 让「同样大小的 part 才合并」成为可判定的局部规则。

**架构推论：** **「校验和是否可信」必须与「校验和是否存在」分开建模。** 把 `checksums_were_regenerated` 做成独立标志，等于承认「元数据可能是被推断出来的」，并要求所有安全判定显式选择是否接受推断结果。

**而有一处主核明显更强：** ClickHouse 用 `MergeTreePartInfo` 的区间元组**在类型层面**保证了「同分区 part 互不相交」这个不变式，并在装载期用 `getPartNameAndCheckFormat` 拒绝不合规名字；主核 `engine/db/` 的堆表只有「页号 + slot」的物理定位，**没有「这段数据的逻辑区间」这个概念**——它的 `pager_get` 只校验页号是否越界，不会校验「这一页当前是否属于这张表」。主核要支持列式/分段存储，第一步就得补上这层区间元数据。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Storages/MergeTree/MergeTreePartInfo.h` | `MergeTreePartInfo` | part 的身份：分区 + 块区间 + 层级 + 变更版本 |
| `src/Storages/MergeTree/MergeTreePartInfo.h` | `min_block` / `max_block` | 插入块号区间，判定 part 是否互不相交 |
| `src/Storages/MergeTree/MergeTreePartInfo.h` | `level` / `mutation` | 合并层级与变更版本 |
| `src/Storages/MergeTree/MergeTreePartInfo.h` | `getKind` | 区分 `Regular` 与 `Patch`（轻量更新的补丁 part） |
| `src/Storages/MergeTree/MergeTreeData.h` | `MergeTreeData` | 表对象，持有全部 part 的有序集合与分区索引 |
| `src/Storages/MergeTree/MergeTreeData.h` | `MutableDataPartsVector` | 可写 part 的向量，替换/装载的载体 |
| `src/Storages/MergeTree/MergeTreeData.h` | `getDataPartsForInternalUsage` | 内部逻辑用的 part 快照 |
| `src/Storages/MergeTree/MergeTreeData.h` | `tryLoadPartsToAttach` | ATTACH 时重新载入 `detached/` 下的 part |
| `src/Storages/MergeTree/IMergeTreeDataPart.h` | `IMergeTreeDataPart` | part 基类：列文件、校验和、粒度、索引 |
| `src/Storages/MergeTree/IMergeTreeDataPart.h` | `isZeroLevel` | `min_block == max_block` 即未合并过的原始 part |
| `src/Storages/MergeTree/IMergeTreeDataPart.h` | `index_granularity_info` | 标记文件与粒度的格式信息 |
| `src/Storages/MergeTree/IMergeTreeDataPart.h` | `hasTrustworthyChecksums` | 校验和「存在且非重新生成」才算可信 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [MergeTree 引擎官方文档](https://clickhouse.com/docs/engines/table-engines/mergetree-family/mergetree)
- [ClickHouse 架构总览](https://clickhouse.com/docs/development/architecture)
- [LSM-tree 原始论文（O'Neil et al., 1996）](https://dl.acm.org/doi/10.1145/223784.223858)

## 与主核 / AI 的关系

ClickHouse 的 part 森林与主核 `engine/db/` 的堆表，是「同一个问题（数据怎么落地）的两种极端答案」。

**其一，段 vs 页。** ClickHouse 的最小存储单位是一个**整目录（part）**，不可变、自带校验和、自带块区间；主核的最小单位是**4KB 页**（`storage/pager.h` 里的 `PageFrame`，`u8 data[PAGE_SIZE]` + `pin_count` + `dirty` + `rec_lsn`），可变、靠 WAL 保证崩溃安全。前者是「批量写、整体换」，后者是「随机写、就地改」。**主核的 pager 里 `rec_lsn` 注释写得很清楚：「这就是 ARIES 的 dirty page table 的最小形式」**——那是为「就地改页」服务的机制；ClickHouse 根本不需要 dirty page table，因为它的新数据本来就在新文件里。

**其二，区间不变式 vs 页号校验。** `MergeTreePartInfo` 的 `min_block`/`max_block` 让「同分区 part 互不相交」成为可判定的类型级事实；主核的 `pager_get` 只做一件事——「page_id 越界 → `E_NOTFOUND`」（见 `pager.h` 的函数注释）。**主核没有「这一页属于哪段逻辑区间」的概念**，它的正确性靠「谁分配了这页谁负责」这条约定，而不是靠元数据。

**其三，校验和的来源 vs 页的类型。** ClickHouse 用 `hasTrustworthyChecksums()` 把「校验和存在」与「校验和可信」分成两件事；主核用 `PT_FREE` 页类型 + `pager_free_rebuild()` 做类似的分层——注释说重建空闲栈「只能放在 WAL 重放之后」，因为重放会把有主的页盖回来。**两者都在回答同一个问题：「这份元数据是权威的还是推断的？」**

**其四，有序集合 vs 空闲栈。** ClickHouse 的 `DataParts` 是有序集合，序遍历即得合并窗口；主核的 `pager_free_count` + 空闲页栈是 LIFO，注释明确说「复用的页在交出去之前会被清零」。**前者按逻辑序组织，后者按复用效率组织**——这正是分析型与事务型的取向差异。

**其五，并行装载 vs 串行恢复。** ClickHouse 的 `loadDataParts` 在装载线程池上并行读 part 元数据；主核的 `recovery_run` 是单线程顺序重放 WAL。**前者可以并行，因为 part 之间无依赖；后者不能并行，因为 LSN 顺序即因果顺序。**

对 agent 工程有五条直接可用的启示。

**其一，「把身份编码进名字」比「把身份存在表里」更抗故障。** part 名字里带块区间，重启时扫目录就能恢复；agent 的产物文件同样应当在文件名/路径里携带可解析的身份（run_id、step、版本），而不是全靠一个中心索引文件。

**其二，「不可变 + 原子替换」是最省心的并发模型。** agent 的中间产物（检索结果、草稿、评估报告）应当一次写完整、再原子换名，不要原地追加。这样任何读者看到的都是完整版本。

**其三，「区间声明」让相邻性可判定。** agent 的上下文分块若也带区间元数据（token 起止、文档偏移），合并/去重/裁剪就都变成区间运算，不必逐条比对内容。

**其四，「证据来源」要作为一等字段。** `hasTrustworthyChecksums` 的思路可以直接搬到 agent：每条记忆/结论都该带「这是实测的、还是推断的、还是模型生成的」标记，让下游能按可信度过滤。

**其五，「层级」是防止无限堆叠的刹车。** agent 的多轮摘要如果只有「合并」没有「层级」，就会不断把旧摘要和新材料混合成越来越模糊的一坨；引入 level（同级才合并）能保住分辨率。

## 数据结构长什么样

### MergeTreePartInfo 的字段

partition_id、min_block、max_block（Int64）、level（UInt32）、mutation（Int64）。

### 排序元组

toTuple() 返回 std::tie(kind, partition_id, min_block, max_block, level, mutation)。

### kind

Regular 与 Patch 两种 —— Patch 是轻量更新的补丁 part。

### 集合

DataParts = std::set<DataPartPtr, LessDataPart>，另有 data_parts_by_info 索引。

### 校验和两位

checksums 与 checksums_were_regenerated —— hasTrustworthyChecksums 同时看两者。

### 为什么是 Int64 块号

全局单调 —— 一类型。

### 为什么 level 是 UInt32

层级 —— 一值。

### 为什么有 mutation

变更版本 —— 一值。

### 为什么有 partition_id

分区 —— 一字符串。

### 为什么有 getKind

Regular 与 Patch —— 一分派。

### 为什么有 toTuple

排序 —— 一方法。

### 为什么有 DataPartPtr

智能指针 —— 一对象。

### 为什么有 LessDataPart

比较器 —— 一结构。

### 为什么有 set 而非 vector

有序去重 —— 一集合。

### 为什么有 data_parts_by_info

按元组查 —— 一索引。

### 为什么有 State

状态 —— 一对象。

### 为什么有 checksums.txt

校验 —— 一文件。

### 为什么有 columns.txt

列清单 —— 一文件。

### 为什么有 primary.idx

主键索引 —— 一文件。

### 为什么有 marks

标记文件 —— 一文件。

### 为什么有 min_block 与 max_block

区间 —— 一对值。

### 为什么有 mutation 与 level

版本与层级 —— 两值。

### 为什么有 kind

类型 —— 一枚举。

### 为什么有 checksums_were_regenerated

可信 —— 一布尔。

### 为什么有 index_granularity_info

粒度 —— 一对象。

### 为什么有 precommitted_parts

中间态 —— 一集合。

### 为什么有 partition_key

分区键 —— 一字段。

### 为什么有 name

名字 —— 一值。

### 为什么有 size

大小 —— 一值。

### 为什么有 part_path

路径 —— 一值。

### 为什么有 index_granularity

粒度 —— 一值。

### 为什么有 level 并

层 —— 一值。

### 为什么有 name 字段

名字 —— 一字符串。

### 为什么有 getPartNameAndCheckFormat

生成与校验 —— 一方法。

### 为什么有 getKind

Kind —— 一方法。

### 为什么有 toTuple 与 operator<=>

排序 —— 一接口。

### 为什么有 Index

索引 —— 一对象。

### 为什么有 Checksums

校验 —— 一对象。

### 为什么有 columns

列 —— 一列表。


### 为什么有 column path

列路径 —— 一值。

### 为什么有 part state

状态 —— 一对象。

### 为什么有 checker

检查器 —— 一对象。

### 为什么有 mutation version

版本 —— 一值。

### 为什么有 min/max block 的 Int64

64 位 —— 一类型。

### 为什么有 level UInt32

层级 —— 一值。

### 为什么有 kind 字段

类型 —— 一值。

### 为什么有 default value

默认 —— 一值。


### 为什么有 getSplit

拆分 —— 一方法。

### 为什么有 getMinBlock

查询 —— 一方法。

### 为什么有 contains

包含 —— 一判断。

### 为什么有 isPatch

判断 —— 一方法。

### 为什么有 set 的 insert

插入 —— 一方法。

### 为什么有 erase

删除 —— 一方法。

### 为什么有 begin/end

遍历 —— 一方法。

### 为什么有 size()

大小 —— 一方法。


### 为什么有 parts 的快照

快照 —— 一对象。

### 为什么有 index_granularity

粒度 —— 一值。

### 为什么有 data part kind

Kind —— 一值。

### 为什么有从句解析

解析 —— 一动作。


### 为什么有 DataPart 的所有权

所有权 —— 一语义。

### 为什么有 remove

删除 —— 一方法。

### 为什么有 range

区间 —— 一概念。

### 为什么有 set 的 key

键 —— 一值。

### 为什么有 overlap 检查

重叠 —— 一检查。

### 为什么有 trusted

可信 —— 一标记。

## 一次操作里数据怎么变

### 一次 一次 INSERT

新建 part → 落盘（列文件 + 标记文件 + checksums.txt 等）→ 进集合。

### 一次 一次装载

loadDataParts 建 active_parts → loadDataPartsFromDisk 并行读元数据。

### 一次 一次事务式替换

precommitted_parts 先落 → rename → 进正式集合。

### 一次 一次 ATTACH

tryLoadPartsToAttach 把 detached/ 里的目录重新载入。

### 一次 一次建 part

INSERT 建新 —— 一动作。

### 一次 一次写列文件

三件套 —— 一落盘。

### 一次 一次进集合

有序 —— 一插入。

### 一次 一次合并

两个 0 级 → 1 级 —— 一升级。

### 一次 一次读

DataPartPtr 快照 —— 一读。

### 一次 一次校验

hasTrustworthyChecksums —— 一判断。

### 一次 一次插入

建 part —— 一动作。

### 一次 一次写文件

写 —— 一动作。

### 一次 一次放集合

放 —— 一动作。

### 一次 一次读列

mmap —— 一动作。

### 一次 一次算覆盖

区间 —— 一判断。

### 一次 一次合并选择

线性窗口 —— 一扫描。

### 一次 一次盘上多一个目录

新 part —— 一目录。

### 一次 一次索引更新

data_parts_by_info —— 一动作。

### 一次 一次字段解析

名字 → 字段 —— 一解析。

### 一次 一次判定零级

零级 —— 一标志。

### 一次 一次读校验

校验 —— 一动作。

### 一次 一次应用 Patch

叠加 —— 一动作。

### 一次 一次装载元数据

load —— 一动作。

### 一次 一次并行读

线程池 —— 一动作。

### 一次 一次建索引

索引 —— 一动作。

### 一次 一次装载失败

失败 —— 一状态。

### 一次 一次新 part

新 —— 一对象。

### 一次 一次替换旧 part

替换 —— 一动作。


### 一次 一次算覆盖

覆盖 —— 一判断。

### 一次 一次判相邻

相邻 —— 一判断。

### 一次 一次排序

排序 —— 一动作。

### 一次 一次插入

插入 —— 一动作。

### 一次 一次删除

删除 —— 一动作。

### 一次 一次替换

替换 —— 一动作。


### 一次 一次释放

释放 —— 一动作。

### 一次 一次重命名

重命名 —— 一动作。

### 一次 一次标记

标记 —— 一动作。

### 一次 一次检查

检查 —— 一动作。

### 一次 一次恢复

恢复 —— 一动作。

### 一次 一次加载

加载 —— 一动作。


### 一次 一次再次检查

复查 —— 一动作。

### 一次 一次最终

最终 —— 一状态。

### 一次 一次完成

完成 —— 一状态。

### 一次 一次记录

记录 —— 一动作。

## 边界与常见误解

- 不是 part 可变：落盘即不可变，修改靠新 part 替换。
- 不是校验和存在即可信：还要 checksums_were_regenerated 为假。
- 不是名字只是装饰：负载格式校验，不合规的目录不会被当成 part。
- 不是装载可串行：几十万个 part 会让启动成为分钟级。
- 不是所有 part 都是常规：Patch 是轻量更新补丁。
- 不是 isZeroLevel 看 level 字段：是 min_block == max_block。

- 不是读要加锁：不可变。
- 不是 level 就是块数：是层级。
- 不是名字可随意：要过格式校验。
- 不是只有常规 part：有 Patch。
- 不是装载一律串行：并行。

- 不是 part 名字可随意起：格式校验。
- 不是 level 是行数：层。
- 不是所有 part 都不相交：同分区才 asserted。
- 不是区间只是提示：正确性前提。

- 不是 partition_id 由用户给：按分区键算。
- 不是所有 part 都同 kind：两类。
- 不是 checksum 存在等于完整：要可信。
- 不是 level 相同才合并是强制：是策略。
- 不是零级就最小：是刚插入。

- 不是 merge 同步：后台。
- 不是 part 删了就没：删目录。
- 不是索引一改就一致：要重建。
- 不是读一次就锁：无锁。
- 不是所有 part 同大小：可大可小。

- 不是所有 part 都可读：损坏的跳过。
- 不是同名 part 合法：格式校验会拒。
- 不是 trusted 为真就永远可信：重新生成后为假。
