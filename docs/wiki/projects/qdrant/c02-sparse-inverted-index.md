---
project: qdrant
feature: sparse-inverted-index
title: 稀疏向量与倒排索引
page_type: feature
schema_version: 2
refs:
  - path: lib/sparse/src/index/inverted_index/mod.rs
    symbols: [InvertedIndex, INDEX_FILE_NAME, get_batch]
  - path: lib/sparse/src/index/posting_list.rs
    symbols: [PostingList]
---

<figure class="wiki-viz" data-viz="qdrant-c02-sparse-inverted-index" data-kind="flow-chart" data-title="Qdrant 稀疏向量与倒排索引：posting list、max_next_weight 剪枝"></figure>

## 一句话职责

用「维度 id → posting list」的倒排表存稀疏向量，给每个 posting 元素附带权重与「后续最大权重」以支持提前剪枝。

## 机制是什么

稠密向量走 HNSW + `VectorStorageEnum`，稀疏向量（只有少量非零维度）走完全不同的路径——`lib/sparse/` crate 的倒排索引。核心抽象是 `InvertedIndex` trait（`inverted_index/mod.rs`，174 行）：

- 数据文件的名字是常量 `INDEX_FILE_NAME = "inverted_index.dat"`。注释解释：旧格式（Qdrant ≤1.9 / sparse ≤0.1.0）没有版本文件，为了区分「旧格式」与「当前格式写了一半的索引」，文件名从 `inverted_index.data` 改成 `inverted_index.dat`。
- `is_cold()` 表示索引是否「冷打开」（留在磁盘上按需换入，读会落盘）；堆上数据与打开时就 populate 的 mmap 返回 false。
- `open_ro` / `open_rw` 两个入口，后者可能做迁移写。
- `get_batch` 按一批 `(user_data, DimOffset)` 取 posting list 迭代器，配合 `Blink` arena 批量访问——这是与 HNSW 层对接的接口。

实现有四种：`InvertedIndexRam`（内存，不持久化，`save()` 直接 panic）、`InvertedIndexCompressedImmutableRam`、`InvertedIndexCompressedMmap`、`inverted_index_ram_builder`。内存版 `InvertedIndexRam`（`inverted_index_ram.rs`，388 行）把 posting 列表拍平成一个 `Vec<PostingList>`，空缺维度填空列表，并预计算 `vector_count`（避免遍历 posting 统计）与 `total_sparse_size`。

**posting 元素有两种**（`posting_list_common.rs`，93 行）：`PostingElement`（`record_id` + `weight`）与 `PostingElementEx`（多一个 `max_next_weight` 字段）。后者是稀疏搜索剪枝的关键：记录「本 posting list 后续元素的最大权重」，如果当前累积分数已经低于「剩余最大可能贡献」，就可以停止扫描。

### 为什么用后缀最大值

要剪枝必须知道「后面可能贡献多少」—— 后缀最大值就是上界，前提是它可信。

### 为什么元素按 record_id 升序

多路归并要按 record_id 对齐 —— 有序列表才能用 skip_to 同步推进。

### 为什么稀疏比 HNSW 轻

稀疏向量只有少量非零维度 —— 倒排表按维度组织，查询只碰非零维度的列表。

### 为什么写入时维护后缀

查询时才维护来不及 —— 提前算好才能剪枝。

### 为什么只对非零维度开迭代器

非零维度才贡献分数 —— 零维度不需要迭代器。

### 为什么列表要支持 skip

跳过大段 —— 不用逐条走。

### 为什么是后缀而不是前缀

往后扫时才知道「后面还有什么」—— 后缀最大权重要提前算。

### 为什么分数不用排序

归并时维护分数与候选 —— 剪枝依赖后缀上界而不是全排序。

## 怎么实现的

**`PostingList`（`posting_list.rs`，675 行）** 是一个有序容器，元素按 `record_id` 升序。核心方法有 `upsert` / `delete`，以及供查询用的迭代器 `PostingListIterator`。

**`PostingListIter` trait** 定义了稀疏搜索热路径的全部原语：`peek()`（看下一个元素）、`skip_to(record_id)`（跳到 ≥ id 的位置，找不到就前移到第一个更大 id）、`skip_to_end()`、`len_to_end()`、`current_index()`、`for_each_till_id(id, ctx, f)`（遍历到 id 为止）、`reliable_max_next_weight()`（该迭代器能否相信 `max_next_weight`）。这些原语让搜索层能「多路归并 + 提前终止」：对查询向量的每个非零维度各开一个迭代器，用 `skip_to` 同步推进到相同 record_id，累加 weight 乘积。

**`max_next_weight` 的维护**在 `PostingElementEx::new` 里初始化为 `DEFAULT_MAX_NEXT_WEIGHT = f32::NEG_INFINITY`，注释说「Needs to be updated at insertion time」——插入新元素时，需要回溯更新前面元素的 `max_next_weight`，保证它确实是后缀最大值。这是用「写入时多花一点」换「查询时大量剪枝」。

**`remove` 用 `saturating_sub`** 更新 `total_sparse_size` 与 `vector_count`（`inverted_index_ram.rs`）：删一个不在索引里的旧向量不会下溢。注释说明 `vector_count` 预计算是为了「avoid having to traverse the posting lists」。

**`from_ram_index_impl` 对 RAM 版只是 `ram_index.into_owned()`**——内存索引到内存索引的「转换」是零拷贝（Cow 已拥有时不复制）。而持久化版本（`InvertedIndexCompressedMmap`）才会真正写 `inverted_index.dat`。

### lose 没有：saturating_sub 的意义

删一个不存在的向量时不能下溢 —— 用饱和减法把总数钳在 0。

### 为什么零拷贝转换

RAM 到 RAM 的 into_owned 不需要复制 —— Cow 已拥有。

### 为什么在 common 里

PostingElement 与 Ex 的公共类型放在 posting_list_common.rs。

### 为什么把值比较与位置分开

skip_to 只负责定位 —— 值比较由调用方用 weight 完成。

## 关键取舍

**源码事实：** `lib/sparse/src/index/inverted_index/mod.rs`（174 行）中 `INDEX_FILE_NAME = "inverted_index.dat"`，注释解释改文件名是为了区分旧格式与写了一半的新格式；`is_cold()` 的 docstring 定义「left on disk and paged in on demand」。inverted_index_ram.rs（388 行）的 `save()` / `open_rw_impl()` 都直接 panic，注释「InvertedIndexRam is never persisted」；`vector_count` 的注释是「pre-computed on build and upsert to avoid having to traverse the posting lists」。posting_list_common.rs（93 行）的 `PostingElementEx::new` 把 `max_next_weight` 初始化为负无穷并注明插入时更新。

**架构推论：** 「改文件扩展名区分格式」是**用命名约定替代版本头**：简单但脆弱，无法表达多选题，只够区分「有版本/无版本」两态。

**架构推论：** 「RAM 索引禁止持久化」把**内存/磁盘实现在类型层彻底分离**：调用方通过 `InvertedIndex` trait 统一使用，但错误用法在编译期/运行期立刻暴露，而不是静默产生半成品文件。

**架构推论：** 「`max_next_weight` 后缀最大值」是**用写入时维护换查询时剪枝**：与 HNSW 的 `lower_bound()` 剪枝是同一思想在不同数据结构上的体现。

**架构推论：** 「按 Blink arena 批量取 posting」把**临时内存分配收敛到 arena**，避免热路径上反复分配——与 HNSW 的 `VisitedPool` 池化同构。

**而有一处主核明显更强：「索引格式版本要能被显式识别与迁移」。** qdrant 用文件名从 `.data` 改 `.dat` 来区分新旧格式，是一种隐式约定；PG 有 `pg_control` 的 `PG_VERSION` 与 `server_version_num`，能明确知道数据目录属于哪个版本并拒绝不兼容打开——**「格式版本显式可查」在主核里是一等公民，在 qdrant 里靠文件名技巧。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/sparse/src/index/inverted_index/mod.rs` | `InvertedIndex` | 倒排索引 trait（174 行） |
| `lib/sparse/src/index/inverted_index/mod.rs` | `INDEX_FILE_NAME` / `get_batch` | 格式名与批量取 posting |
| `lib/sparse/src/index/inverted_index/inverted_index_ram.rs` | `InvertedIndexRam` | 内存倒排索引（388 行） |
| `lib/sparse/src/index/posting_list.rs` | `PostingList` | posting 有序容器（675 行） |
| `lib/sparse/src/index/posting_list_common.rs` | `PostingElementEx` | 带 `max_next_weight` 的元素 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：稀疏向量](https://qdrant.tech/documentation/concepts/vectors/#sparse-vectors)
- [信息检索倒排索引综述](https://en.wikipedia.org/wiki/Inverted_index)

## 与主核 / AI 的关系

稀疏倒排索引对应主核的**全文索引 / GIN 索引**能力。

**`InvertedIndex` 的 `get_batch`** 对应 PG 的 GIN 索引 `gin_extract_query` + consistent 函数：按查询词批量取 posting list，再逐项判定匹配。

**`max_next_weight` 后缀最大值**对应 PG GIN 的 `gin_tidbitmap` 与 bitmap 合并时的成本估算：用摘要信息提前淘汰不可能的候选，减少回表。

**`is_cold()` 与 mmap 变体**对应 PG 的 `pg_class.relpages` / `pg_stat` 的数据冷热区分与 `effective_cache_size` 参数——**规划器要知道数据在内存还是磁盘**。

**`vector_count` / `total_sparse_size` 预计算**对应 PG 的 `pg_class.reltuples` / `pg_relation_size`——**元数据预先统计，避免每次遍历全量数据**。

**「格式版本靠文件名区分」的差距**对应 PG 的 `pg_control` 版本头和 `pg_upgrade` 的显式迁移协议——**版本要显式可查、可迁移**。

对 agent 工程最直接的价值有五条。其一，**「稀疏与稠密走不同索引」**——agent 的关键词检索与语义检索要分开建索引。其二，**「后缀最大值剪枝」**——agent 的多路归并检索要有提前终止条件。其三，**「内存/磁盘实现类型分离」**——agent 的存储后端别混用错误。其四，**「元数据预计算」**——agent 的统计量（数量/大小）要缓存，别每次全扫。其五，**「格式版本显式化」**——agent 的持久化数据要有明确版本号，别靠文件名猜。

## 先讲个场景

### 场景一：稀疏向量走另一条路

稠密向量走 HNSW 与 VectorStorageEnum，稀疏向量只有少量非零维度，走 lib/sparse/ crate 的倒排索引。

### 场景二：文件改名的缘由

旧格式（Qdrant ≤1.9 / sparse ≤0.1.0）没有版本文件 —— 文件名从 inverted_index.data 改成 inverted_index.dat 以区分旧格式与写了一半的新格式。

### 场景三：后缀最大权重剪枝

PostingElementEx 带 max_next_weight：记录本 posting list 后续元素的最大权重，当前分数低于它就可停。

### 场景四：多路归并

对查询向量的每个非零维度各开一个迭代器，用 skip_to 同步推进到相同 record_id，累加 weight 乘积。

### 场景五：冷打开的代价

is_cold 为真表示数据留在磁盘上按需换入 —— 读会落盘，但与 populate 时加载的行为不同。

### 场景六：写入时多花一点

max_next_weight 维护「用写入时多花一点换查询时大量剪枝」—— 与 HNSW 的 lower_bound 剪枝同一思想。

### 场景七：isEmpty 与空列表

空缺维度填一个空列表 —— 访问任何维度都有对象，不用判空。

## 数据结构长什么样

### InvertedIndex trait

INDEX_FILE_NAME = inverted_index.dat；is_cold() 表示冷打开（留在磁盘上按需换入，堆上数据与 populate 的 mmap 返回 false）；open_ro / open_rw 两个入口；get_batch 按 (user_data, DimOffset) 取迭代器。

### InvertedIndexRam

把 posting 列表拍平成一个 Vec<PostingList>，空缺维度填空列表；预计算 vector_count 与 total_sparse_size。

### PostingElement 与 PostingElementEx

PostingElement：record_id 加 weight；PostingElementEx 多一个 max_next_weight —— 稀疏搜索剪枝的关键。

### PostingList

元素按 record_id 升序；upsert / delete 与 PostingListIterator；len 给出桶内元素数。

### 四种实现

InvertedIndexRam（内存，不持久化）、InvertedIndexCompressedImmutableRam、InvertedIndexCompressedMmap 与 inverted_index_ram_builder —— 按需选。

### InvertedIndex 实现的四种

InvertedIndexRam、InvertedIndexCompressedImmutableRam、InvertedIndexCompressedMmap 与 inverted_index_ram_builder —— 内存、不可变内存、mmap、构建器。

### get_batch 的参数

一批 (user_data, DimOffset) —— user_data 是用户数据、DimOffset 是维度序号。

### reliable_max_next_weight 的契约

迭代器能相信 max_next_weight 时才允许剪枝 —— trait 方法显式回答。

### Blink arena

Blink arena 做批量访问的缓冲 —— 指针是 arena 里分配的。

### DEFAULT_MAX_NEXT_WEIGHT

初始为负无穷（f32::NEG_INFINITY）—— 插入时更新，代表「后面还没有更大权重的元素」。

### PostingList 的 skip 原语

peek、skip_to、skip_to_end、len_to_end、current_index —— 一个迭代器的完整游标接口。

### 稀疏向量的一般形状

(维度 id, 权重) 对的集合 —— 非零维度很少，所以维度 id 也存。

### total_sparse_size 的用途

总稀疏大小 —— 资源估算与内存计量。

### 为什么元素按 record_id 排序

列表按编号升序 —— 有序容器，可以用二分或跳跃查找。

### skip_to 的返回

返回跳到的元素 —— 找不到时前移后的位置。

### upsert 与 delete

PostingList 的两个修改入口 —— 都维持有序。

### DimOffset 的含义

DimOffset 是维度偏移量 —— get_batch 里描述哪个维度。

### user_data 的含义

user_data 是用户自定义的数据 —— 与 DimOffset 一起传给 get_batch。

### Blink arena 批量访问

配合 Blink arena 批量访问 posting 列表 —— 不是逐条。

### 四种实现的区分

RAM 版不持久化、ImmutableRam 已压缩不可变、Mmap 映射文件、ram_builder 构建中间态。

### 维度的稀疏性

一个稀疏向量的非零维度集合 —— 查询只对这些集合里的维度开迭代器。

### posting list 的长度变化

upsert 插入元素时长增加；delete 删除时长度减少 —— 列表长度动态变化。

### index.rs 的入口

lib/sparse 的入口索引文件 —— InvertedIndex 的公共 API。


### 稀疏索引的骨架

trait、四种实现、posting 列表与两种元素、迭代器原语 —— 这些就是全部数据结构。

### 一个维度 id 对一个桶

按维度 id 取 posting list ------------------------------------------------------------------------------------------------------------------------------------ 没有哈希。


### 为什么要预计算 total_sparse_size

资源预算与内存估算直接读它 —— 不必遍历 posting 列表。

### 元素的数量级

稀疏向量的非零维度通常很少 —— 每个列表里的元素也不多，这样归并代价可控。


### 为什么叫 InvertedIndex

按「维度」而不是按「文档」组织 —— 同一个维度的所有记录挤在一个 posting list 里，查询只看查询里有的那些维度。

## 一次操作里数据怎么变

### 一次 upsert

在有序 PostingList 里插入或更新一个 (record_id, weight)，并回溯更新前面元素的 max_next_weight —— 保证后缀最大值成立。

### 一次 PostingListIter 的调用

peek 看下一个；skip_to(record_id) 跳到 >= id，找不到就前移到第一个更大的 id；skip_to_end、len_to_end、current_index 给位置信息；for_each_till_id(id, ctx, f) 遍历到 id 为止。

### 一次 reliable_max_next_weight

该迭代器能否相信 max_next_weight —— 不能相信就不剪枝。

### 一次 remove

用 saturating_sub 更新 total_sparse_size 与 vector_count —— 删一个不在索引里的旧向量不会下溢。

### 一次 from_ram_index_impl

RAM 版只是 ram_index.into_owned() —— 零拷贝；持久化版本（InvertedIndexCompressedMmap）才真正写 inverted_index.dat。

### 一次 get_batch

按一批 (user_data, DimOffset) 取 posting list 迭代器，配合 Blink arena 批量访问 —— 与 HNSW 层对接的接口。

### 一次 skip_to 的推进

跳到 >= record_id 的位置；找不到就前移到第一个更大 id —— 调用方按返回值判断是否命中。

### 一次 for_each_till_id

遍历到 id 为止并调用回调 f —— 带上下文 ctx，可累加分数。

### 一次多路归并的终止

分数低于剩余最大贡献就停 —— 依赖 reliable_max_next_weight 给出可信上界。

### 一次向量计数的维护

upsert 时 vector_count 递增、remove 时 saturating_sub 递减 —— 总数与稀疏大小都靠它。

### 一次 max_next_weight 的回溯

插入新元素时，新元素的权重比前面某些元素的后缀最大值大 —— 前面那些要更新。

### 一次 reliable 为假的剪枝

不能相信 max_next_weight 时不做剪枝 —— 加安全。

### 一次 per-record 的分数

每个 record 维护自己的分数，多路迭代器按 record_id 对齐累加乘积。

### 一次向量块的头

posting list 的指针在前，元素数组在后 —— 访问时先读头再定长度。

### 一次 skip_to_end

跳到末尾 —— 用于快速略过剩余元素。

### 一次 current_index

返回当前游标位置 —— 与列表长度比较可知道进度。

### 一次 len_to_end

当前到最后还有多少元素 —— 预算估计用。

### 一次 for_each_till_id 的 ctx

上下文对象 ctx 传给回调 —— 累积分数用。

### 一次 score 累加

每个 record 的分数 = 查询 weight 乘积之和 —— 各维度的贡献相加。

### 一次批量迭代器的复用

get_batch 拿到迭代器后由调用方复用 —— 不用每查询重建。

### 一次与 HNSW 层的对接

get_batch 是与 HNSW 层对接的接口 —— 两端都按 record_id 对齐。

## 边界与常见误解

- 「稀疏向量也走 HNSW」：不是，稀疏走 lib/sparse 的倒排索引 —— 完全不同的路径。
- 「文件名随便」：改名是为了区分旧格式与写了一半的新格式 —— 不要改回去。
- 「is_cold 只是提示」：冷打开的索引读会落盘 —— 性能特性。
- 「InvertedIndexRam 能持久化」：save() 与 open_rw_impl() 都直接 panic —— InvertedIndexRam is never persisted。
- 「max_next_weight 不用维护」：插入时必须回溯更新，否则排序剪枝会出错。
- 「skip_to 找不到就报错」：找不到就前移到第一个更大 id —— 调用方要检查返回。
- 「vector_count 是现算的」：预计算 on build and upsert —— 避免遍历 posting。
- 「remove 可以直接减」：用 saturating_sub —— 删不存在向量不会下溢。
- 「ram_index 转换有拷贝」：Cow 已拥有时不复制 —— into_owned 零拷贝。
- 「关于「旧格式无版本文件」」：改文件名只够区分两态，无法表达更多格式版本。

- 为什么只够两态：文件名只区分有无版本文件 —— 无法表达更多格式版本。
- 谁负责写盘：持久化版本（InvertedIndexCompressedMmap）才真正写 inverted_index.dat。

- 为什么重命名：旧格式与写了一半的新格式都可能是 .data —— 改成 .dat 区分。
- 为什么需要 reliable：后缀最大值依赖插入时维护 —— 代价没付就不给剪枝。

- 一个维度一个列表：每个维度 id 对应一个 posting list —— 稀疏向量的倒排就是按维度组织。
- 空列表的内存开销：空缺维度填一个空列表 —— 维度空间大时本身也有开销。
