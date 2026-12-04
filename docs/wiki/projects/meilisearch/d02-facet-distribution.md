---
project: meilisearch
feature: facet-distribution
title: facet 计数与分级桶
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/search/facet/facet_distribution.rs
    symbols: [FacetDistribution, OrderBy, DEFAULT_VALUES_PER_FACET, LINEAR_SCAN_CANDIDATES_THRESHOLD]
  - path: crates/milli/src/heed_codec/facet/mod.rs
    symbols: [FacetGroupKey, FacetGroupValue, FacetGroupKeyCodec]
  - path: crates/milli/src/search/facet/facet_range_search.rs
    symbols: [FacetRangeSearch, find_docids_of_facet_within_bounds]
---
## 一句话职责

facet 值不是一条条存的，而是按层级分组存成「区间 → 文档位图」的树；计数与范围检索都是在这棵树上做带位图求交的剪枝遍历。

## 机制是什么

facet 的存储结构定义在 `heed_codec/facet/mod.rs`：

```rust
pub struct FacetGroupKey<T> {
    pub field_id: u16,
    pub level: u8,
    pub left_bound: T,
}

pub struct FacetGroupValue {
    pub size: u8,
    pub bitmap: RoaringBitmap,
}
```

键是「字段号 + 层级 + 左边界」，值是「本组包含多少个子项 + 这组覆盖的文档位图」。编码顺序在 `FacetGroupKeyCodec::bytes_encode` 里固定：

```rust
v.extend_from_slice(&value.field_id.to_be_bytes());
v.extend_from_slice(&[value.level]);
let bound = T::bytes_encode(&value.left_bound)?;
v.extend_from_slice(&bound);
```

字段号大端在前、层级单字节、然后才是边界值——**LMDB 的键序因此自动变成「按字段号聚簇、字段内按层级、层内按值序」**，一次 `range` 加字段号前缀就等于「只在这个字段的这个层级里扫」。

`level = 0` 是叶子（每个具体值一条），`level > 0` 是聚合组（覆盖一段连续值）。`get_highest_level` 靠反向迭代字段号前缀取最大 `level`，`get_first_facet_value` / `get_last_facet_value` 靠正向/反向迭代 `level 0` 前缀取两端——三个 helper 都不需要额外元数据，全靠键编码的顺序性。

`FacetDistribution` 是计数入口，它的可配置项很少但每个都影响代价：

```rust
pub const DEFAULT_VALUES_PER_FACET: usize = 100;
const LINEAR_SCAN_CANDIDATES_THRESHOLD: u64 = 3000;
const SAMPLE_CANDIDATES: usize = 1000;
```

`OrderBy` 三档：`Lexicographic`（默认）、`Count`、`SampledCount`。`Display` 实现把它们写成 `"alphabetically"` / `"by count"` / `"sampled by count"`。

## 怎么实现的

两种遍历策略分别在 `facet_distribution_iter.rs` 里：

**字典序遍历**用递归下钻，`iterate(candidates, highest_level, first_bound, usize::MAX)` 从最高层开始，只有与 `candidates` 求交非空才继续往下一层走。

**按计数遍历**用一个 `BinaryHeap`：

```rust
#[derive(Debug, PartialOrd, Ord, PartialEq, Eq)]
struct LevelEntry<'t> {
    count: u64,
    level: Reverse<u8>,
    left_bound: &'t [u8],
    group_size: u8,
    any_docid: u32,
}
```

字段顺序即排序键，注释写得很清楚：「The order of the fields determines the order in which the facet values will be returned. This struct is inserted in a BinaryHeap and popped later on.」`level` 用 `Reverse` 包一层，让**层级小的优先弹**（叶子先出）。初始化时对最高层做一次全扫：

```rust
let intersection = CboRoaringBitmapCodec::intersection_with_serialized(value.bitmap_bytes, candidates)?;
let count = intersection.len();
if count != 0 { heap.push(LevelEntry { count, level: Reverse(key.level), left_bound: key.left_bound, group_size: value.size, any_docid: intersection.min().unwrap() }); }
```

`intersection_with_serialized` 值得注意：**位图始终处于序列化形态**，求交不先解码成堆对象。`any_docid` 取 `intersection.min()`——任意一个命中文档号，用来事后回溯出原始 facet 字符串（字符串值存的是归一化形式，原文要另查 `facet_id_normalized_string_strings`）。

`FacetDistribution` 在候选集大小上做策略切换：`LINEAR_SCAN_CANDIDATES_THRESHOLD = 3000` 以下走线性扫描，以上走树遍历；`SampledCount` 再抽 `SAMPLE_CANDIDATES = 1000` 个候选估算计数。这是典型的「小集合直接算、大集合才建索引结构」双路径。

范围检索在 `facet_range_search.rs`。`find_docids_of_facet_within_bounds` 先把 `Bound<T>` 编码成 `Bound<&[u8]>`（因为要拿字节做比较），再从 `(field_id, level: 0, left_bound: 起点)` 起 `range` 扫：

```rust
let should_skip = match self.left {
    Bound::Included(left) => left > key.left_bound,
    Bound::Excluded(left) => left >= key.left_bound,
    Bound::Unbounded => false,
};
let should_stop = match self.right {
    Bound::Included(right) => right < key.left_bound,
    Bound::Excluded(right) => right <= key.left_bound,
    Bound::Unbounded => false,
};
```

`continue` / `break` 分工明确，逐层版本在高层做「整组跳过或整组吸收」：若某组在整个区间内 `RangeBounds::contains` 成立，直接并上位图（必要时先与 `universe` 求交）；若完全在区间外就跳过；只有跨界才下钻。注释在 `universe` 字段上点明这是「Great performance optimizations can be achieved by only fetching values matching this subset」。

每个 `range` 循环都有一条防御：`if key.field_id != self.field_id { break; }` 或 `return Ok(())`——因为右界是无界，键序跨字段会泄漏到下个字段。这是把「键前缀即命名空间」当成不变量来守。

## 关键取舍

**源码事实：** `heed_codec/facet/mod.rs` 的 `FacetGroupKeyCodec::bytes_encode` 按 `field_id` 大端 → `level` 单字节 → 边界值 的顺序拼键，`FacetGroupValue` 是 `{size: u8, bitmap: RoaringBitmap}`；`facet_distribution.rs` 定义 `DEFAULT_VALUES_PER_FACET = 100`、`LINEAR_SCAN_CANDIDATES_THRESHOLD = 3000`、`SAMPLE_CANDIDATES = 1000`；`facet_distribution_iter.rs` 的 `LevelEntry` 注释声明「The order of the fields determines the order in which the facet values will be returned」并用 `Reverse<u8>` 让小层级先弹；`facet_range_search.rs` 的 `universe` 字段注释是「Great performance optimizations can be achieved by only fetching values matching this subset」。

**架构推论：** 把「层级」编进键而不是存成树指针，让一次 LMDB `range` 就能取到「某字段某层级的全部组」，无需先加载树结构；代价是层级变更要重写整段键（见 `update/facet/` 的三套实现：`bulk` / `incremental` / `new_incremental`）。

**架构推论：** 双路径（线性 vs 树）以 3000 为界，把「小候选集时建堆遍历反而更慢」的现实写成了常量；代价是阈值附近性能不连续，且 3000 这个数只能靠经验维持。

**架构推论：** `SampledCount` 用 1000 个样本估计数，把 facet 计数从「精确」降级为「近似」；代价是 UI 上的数量会随样本变化抖动——这是产品层明示接受的。

**而有一处主核明显更强：** 主核 `engine/db/` 的 JSON 模态有 `json_ovf.c` 与 `json_path.c` 做路径索引，catalog 里登记了可索引路径与类型，查询层能按「路径 + 类型」选择算子并有代价估计；meilisearch 的 facet 只有「可过滤 / 可排序 / 可比较」几档布尔能力（`FilterableAttributesFeatures`），同一个字段无论基数 10 还是 100 万都走同一套分组遍历，没有基于基数自动选策略的机制——阈值 3000 是对候选集而言，不是对值域而言。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/search/facet/facet_distribution.rs` | `FacetDistribution` | facet 计数入口与候选集过滤 |
| `crates/milli/src/search/facet/facet_distribution.rs` | `OrderBy` | 字典序 / 计数 / 抽样计数三档 |
| `crates/milli/src/search/facet/facet_distribution.rs` | `DEFAULT_VALUES_PER_FACET` | 每个 facet 默认取值上限 100 |
| `crates/milli/src/search/facet/facet_distribution.rs` | `LINEAR_SCAN_CANDIDATES_THRESHOLD` | 线性扫描与树遍历的分界 3000 |
| `crates/milli/src/heed_codec/facet/mod.rs` | `FacetGroupKey` | 字段号 + 层级 + 左边界的复合键 |
| `crates/milli/src/heed_codec/facet/mod.rs` | `FacetGroupValue` | 组大小与组位图 |
| `crates/milli/src/heed_codec/facet/mod.rs` | `FacetGroupKeyCodec` | 大端字段号 + 层级 + 边界值的键编码 |
| `crates/milli/src/search/facet/facet_range_search.rs` | `FacetRangeSearch` | 分层范围检索器与 universe 求交 |
| `crates/milli/src/search/facet/facet_range_search.rs` | `find_docids_of_facet_within_bounds` | 区间到文档位图的入口 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：facet 与聚合](https://www.meilisearch.com/docs/learn/filtering_and_sorting/facets)
- [RoaringBitmap 论文与实现](https://roaringbitmap.org/)
- [LMDB 设计说明](http://www.lmdb.tech/doc/)

## 与主核 / AI 的关系

facet 在两边都是「按值分组求文档集」，但索引结构的复杂度差一个量级。

**「层级编进键」对应主核 `engine/db/` 的 B 树页布局。** 主核的 `btree_page.c` 把「内节点/叶子」区分在页头标志位里，靠页号跳转；meilisearch 把层级写成键的一个字节，靠键序扫描。前者支持原位分裂，后者的一切层级变更都要重写键区间。

**「位图始终序列化求交」对应主核的位图运算。** 主核的过滤结果是内存位图（`RoaringBitmap` 式的集合），求交在内存里；meilisearch 从 `CboRoaringBitmapCodec::intersection_with_serialized` 一路保持「不解码"，把 I/O 与内存的边界画在了求交之内。

**「3000 阈值双路径」对应主核的 `WHERE` 计划选择。** 主核按索引行数统计选索引扫或顺序扫，meilisearch 只按候选集大小选遍历方式。

**「SampledCount 抽样」对应主核的 `EXPLAIN` 里的估算行数。** 主核把「估算」与「实际」分成两个数字（`rows` 与 `actual rows`），meilisearch 的抽样计数直接就是返回给用户的值，没有「这是估算」的字段。

对 agent 工程最直接的五条启示：其一，**把层级编进键能让一次区间扫取到整层**，比树指针更适合 KV 存储；其二，**位图求交要在序列化形态上做**，解码一次就丢掉全部优势；其三，**双路径阈值要写清它针对什么量**（这里是候选集不是值域），否则后人无从调整；其四，**键前缀即命名空间，必须显式防越界**，无界右界的 `range` 一定要检查字段号；其五，**抽样估算要能被调用方识别**，返回值里缺一个 `estimated` 标记就是设计缺口。
