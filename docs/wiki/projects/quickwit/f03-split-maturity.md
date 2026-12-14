---
project: quickwit
feature: split-maturity
title: SplitMaturity 成熟度
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [SplitMaturity, SplitMetadata, is_mature, maturity_unix_timestamp, Mature, Immature]
  - path: quickwit/quickwit-metastore/src/metastore/mod.rs
    symbols: [ListSplitsQuery, SortBy, MaturityTimestamp, mature]
  - path: quickwit/quickwit-metastore/src/metastore/postgres/utils.rs
    symbols: [MaturityTimestamp]
  - path: quickwit/quickwit-search/src/lib.rs
    symbols: [extract_split_and_footer_offsets, list_relevant_splits, is_mature]
  - path: quickwit/quickwit-search/src/leaf.rs
    symbols: [SplitIdAndFooterOffsets, is_mature, leaf_search_single_split]
  - path: quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs
    symbols: [StableLogMergePolicy, split_maturity, merge_operations, is_mature]
---

# SplitMaturity 成熟度

## 先讲个场景

你运维一个日志索引，发现刚写进去的小 split 很快就被合并成更大的 split，而几个月前的老 split 却一直安安静静地待着，再也不参与合并。查询侧的行为也有微妙差别：带时间排序的查询跑起来时，某些刚写入的 split 会被特殊对待，而老 split 走的是常规路径。你去翻配置，看到 `maturation_period` 这个参数，却不清楚它到底控制了什么——是"多久之后才能查"，还是"多久之后不再合并"？

答案藏在 `SplitMaturity` 这个枚举里。它只有两档：`Mature`（成熟）和带一个时长的 `Immature`（未成熟）。成熟度判定的公式是"发布时间 + 成熟周期 ≤ 当前时间"，跨过这条线才算成熟。但最反直觉的一点是：**成熟度不是可见性开关**——未成熟的 split 照样被搜索，只是还会被合并器挑中继续合并；成熟 split 则被合并器排除，再也不参与合并。这就是为什么它在查询侧会引起特殊处理：搜索计划会针对"成熟且带时间排序"的 split 做缓存键优化，而不是跳过它。

这一页讲清三件事：成熟度如何由时间与配置算出、它如何在 metastore 查询和搜索计划里被使用、以及为什么"成熟"的语义是"不再合并"而不是"可以查询"。

## 一句话职责

`SplitMaturity` 用一个 `Mature` / `Immature { maturation_period }` 的二值枚举描述 split 相对合并策略的成熟状态：`SplitMetadata::is_mature(now)` 用 `create_timestamp + maturation_period` 与当前时间比较给出判定，成熟 split 被合并器排除在合并之外，但未成熟 split 仍然可见、仍被搜索，只是会被额外处理（如时间排序查询缓存键的稳定化）。

## 机制是什么

### 两档成熟度与一条时间阈值

`split_metadata.rs` 里的 `SplitMaturity` 枚举有两个变体：`Mature`，以及 `Immature { maturation_period: Duration }`。后者用 `#[serde(rename = "maturation_period_millis")]` 把 Rust 的 `Duration` 序列化成毫秒数。判定函数 `is_mature(&self, datetime: OffsetDateTime)` 逻辑很直白：如果是 `Mature` 直接返回 true；如果是 `Immature`，就比较 `self.create_timestamp + time_to_maturity.as_secs() as i64 <= datetime.unix_timestamp()`。

换句话说，成熟度是一个基于发布时间的绝对阈值，不是"最近有没有被查过"。`create_timestamp` 在 split 创建时固定， maturation_period 来自合并策略配置。两者相加得到"成熟时刻"，当前时间越过它就成熟。这个公式也解释了为什么配置里叫"成熟周期"而不是"合并间隔"——它固定的是从出生到不再合并的时长。

### `maturity_unix_timestamp` 与 metastore 的列

`SplitMetadata::maturity_unix_timestamp()` 返回成熟时刻的 Unix 秒：`Mature` 返回 0， `Immature` 返回 `create_timestamp + maturation_period.as_secs()`。metastore 在 splits 表里存一个 `maturity_timestamp` 列，注释明确写着"matching the metastore's stored `maturity_timestamp` column"——成熟 split 用 0 表示，这样 `<= 评估时间` 的过滤条件对两者都成立。

Postgres 后端的查询构造器在 `utils.rs` 里利用这一列：`ListSplitsQuery.mature` 是 `Bound<OffsetDateTime>`，`Bound::Included(evaluation_datetime)` 时构造 `maturity_timestamp == to_timestamp(0) OR maturity_timestamp <= to_timestamp(eval)`，`Bound::Excluded` 时用 `maturity_timestamp > to_timestamp(eval)`。这一支把"按成熟度筛选"下推到 SQL，metastore 不必把全部 split 读进内存再逐个调用 `is_mature`。

### 成熟度从配置里来

成熟周期由合并策略给出。`StableLogMergePolicy::split_maturity(split_num_docs, _)` 的实现是一个短路：如果 `split_num_docs >= self.split_num_docs_target`（split 已经达到目标文档数），返回 `Mature`；否则返回 `Immature { maturation_period: self.config.maturation_period }`。这条规则是关键——大的 split 一旦长到目标大小就立刻成熟，不再参与合并；只有小 split 才需要在时间窗口里等待被继续合并。

`NopMergePolicy` 则永远返回 `Mature`——不合并的策略下所有 split 都视为成熟。`const_write_amplification` 策略有自己的分支，文档数达到二级目标或合并次数达到阈值都直接成熟。不同策略对"成熟"的具体条件不同，但都通过 `MergePolicy::split_maturity` 这个统一接口产出 `SplitMaturity`，writer 在生成 split 时把它写进元数据。

### 合并器如何排除成熟 split

`StableLogMergePolicy::merge_operations` 第一步就是 `remove_matching_items(splits, |split| split.is_mature(OffsetDateTime::now_utc()))`，把成熟 split 从候选列表里摘出去，剩下的才进入分层与候选选择。`mod.rs` 的测试里也断言"Merges should not contain mature splits"。这就是"成熟=不再合并"的直接兑现：成熟度是合并器的排除条件，不是查询的可见性条件。

### 查询侧为什么也读成熟度

`quickwit-search/src/lib.rs` 的 `extract_split_and_footer_offsets` 把每个 split 的 `is_mature(now)` 结果塞进 `SplitIdAndFooterOffsets.is_mature` 字段，随搜索计划下发到 leaf。leaf 的 `leaf_search_single_split` 在 `keep_hits_from_one_mature_split`（即 `request.max_hits > 0 && leaf_search_cache.is_enabled()`）时，挑一个成熟的 split 保留完整请求，使缓存键在时间窗口移动时仍然稳定。这里成熟度影响的是查询结果缓存的效率，不是"能不能搜"——未成熟 split 照样被 `split_filter.optimize` 处理、照样被收集。

<figure class="wiki-viz" data-viz="quickwit-maturity-threshold" data-kind="curve-plot" data-title="split 年龄与成熟度阈值：发布时间加成熟周期跨过当前时间才判为成熟"></figure>

## 数据结构长什么样

### `SplitMaturity` 的两种形态

| 形态 | 序列化 | 判定结果 | 含义 |
|---|---|---|---|
| `Mature` | 无 maturation_period 字段 | 恒为 true | 不再参与合并，metastore 列记 0 |
| `Immature` | `{"type":"immature","maturation_period_millis":N}` | 到期后转 true | 小 split 等待继续合并的窗口 |

枚举用 `#[serde(tag = "type")]` 之类的形态把类型写进记录，`Immature` 的时长以毫秒存。`maturation_period_millis` 是配置到元数据的桥梁：合并策略在生成 split 时算出时长，写进 `SplitMetadata.maturity`，之后判定就不再依赖策略配置——即使配置改了，已生成的 split 仍按创建时记录的周期判成熟。

### `SplitMetadata` 里与成熟度相关的字段

`SplitMetadata` 里参与成熟度计算的有两个字段：`create_timestamp: i64`（创建时间，也是成熟计算的起点）与 `maturity: SplitMaturity`（成熟状态）。前者在 `for_test` 之外由 `utc_now_timestamp()` 在 split 创建时填一次，后者由合并策略的 `split_maturity` 产出。两者搭配形成一条"出生即定"的成熟曲线——不随查询负载变化，只随时间单调推进。

### 从元数据到搜索计划

搜索侧把 split 元数据压成一个轻量结构 `SplitIdAndFooterOffsets`：

```rust
pub struct SplitIdAndFooterOffsets {
    pub split_id: String,
    pub split_footer_start: u64,
    pub split_footer_end: u64,
    pub timestamp_start: Option<i64>,
    pub timestamp_end: Option<i64>,
    pub num_docs: u64,
    pub is_mature: bool,
}
```

`is_mature` 与 footer 偏移、时间范围、文档数一起下发到 leaf，让 leaf 不必回 metastore 再查一次。这个结构也用在 distributed search 的 gRPC 消息里，跨节点传输时保持同一份成熟度判定。注意 `is_mature` 是下发那一刻算出的布尔值，不是实时重算——一个在传输途中跨过阈值的 split 仍带着 `false`，要到下一次搜索规划才更新。

再看这七个字段的分工：`split_id` 与 `split_footer_start/end` 决定"去哪读正文"，`timestamp_start/end` 供 `CanSplitDoBetter` 做时间剪枝，`num_docs` 决定成本评分，而 `is_mature` 只服务于缓存键选择。把成熟度与这些只读字段压进同一个轻量结构，是因为 leaf 侧打开 split 后不需要再回 metastore 查询任何东西——一次下发就能完成剪枝、打开、收集与缓存的全部判断。这也是"成熟度下沉"的真实含义：它随元数据一起走，而不是 leaf 自己重算。

### metastore 查询里的成熟度边界

`ListSplitsQuery.mature: Bound<OffsetDateTime>` 支持三种形态：`Unbounded` 不过滤；`Included(t)` 取"在 t 时刻已成熟"的 split（含 `maturity_timestamp == 0`）；`Excluded(t)` 取"在 t 时刻仍未成熟"的 split。配合 `SortBy::MaturityTimestamp`（按 `maturity_timestamp ASC, split_id ASC` 排序），合并规划器在积压时能优先处理最接近成熟的 split——注释明确写着"under a backlog, the splits closest to becoming mature are processed first"。

注意 `mature` 字段在 `ListSplitsQuery` 里没有 `#[serde(default)]` 标注，与紧邻的 `included_split_ids`/`excluded_split_ids`（都有 `#[serde(default)]` 以兼容滚动升级）形成对照。这提醒读者：成熟度过滤是配套能力，跨版本混用时不能假设老 caller 省略该字段仍能反序列化——真正需要跨节点兼容的字段会显式标注默认值。

<figure class="wiki-viz" data-viz="quickwit-maturity-search-branch" data-kind="flow-chart" data-title="成熟与未成熟 split 在搜索计划里的分支：都进计划，只有时间排序缓存键不同"></figure>

## 怎么实现的

### 第一步：writer 生成 split 时固化成熟度

索引流水线产出 split 时，合并策略的 `split_maturity(num_docs, num_merge_ops)` 被调用。对 stable-log 策略：达到 `split_num_docs_target` 的 split 直接 `Mature`，否则带上配置的 `maturation_period` 成为 `Immature`。这个结果被写进 `SplitMetadata.maturity`，随元数据一起 stage 进 metastore。从这一刻起，这个 split 何时成熟就已确定——后续改配置不会影响它。

### 第二步：is_mature 用发布时间加周期判定

`is_mature(datetime)` 对 `Mature` 恒真；对 `Immature`，把 `create_timestamp` 加上 `maturation_period` 的秒数，与传入时间的 Unix 秒比较。注意这里用的是 `as_secs()` 截断到秒——配置里的毫秒精度在判定中被截断，所以一个 1500ms 的周期实际按 1 秒算。判定函数接收外部传入的时间而不是自己取 `now`，这让测试可以注入固定时间、也让不同组件（合并器、metastore、搜索）用各自的"当前时间"评估同一个 split。

### 第三步：metastore 用 SQL 列做批量筛选

Postgres 后端不逐个调用 `is_mature`，而是用 `maturity_timestamp` 列。`to_split_query_sql` 里对 `query.mature` 的 `Included`/`Excluded` 分支构造 SQL，把成熟度过滤下推到数据库。列值对 `Mature` split 是 0，`to_timestamp(0)` 表示 1970 年，自然满足 `<= 任何评估时间`；`Immature` split 存的是 `create_timestamp + period`，只在评估时间越过它时才满足。这条设计让"查所有已成熟 split"变成一次索引列扫描。

### 第四步：合并器按成熟度切分候选

`StableLogMergePolicy::merge_operations` 第一步用 `is_mature(now_utc)` 把成熟 split 从候选列表里移除。剩下的未成熟 split 按 `cmp_splits_by_reverse_time_end` 排序（时间终点倒序、文档数、split id 保证确定性），进入 `build_split_levels` 分层与 `merge_candidate_from_level` 选择。注释把"mature split"定义为"a split that won't undergo any merge operation in the future"——成熟度的语义被明确绑定到合并，而不是查询。

### 第五步：搜索规划把成熟度下沉到 leaf

`list_relevant_splits` 取出 `Published` split 的元数据，`extract_split_and_footer_offsets` 逐个算 `is_mature(now)` 塞进 `SplitIdAndFooterOffsets`。这些轻量结构随搜索请求下发。leaf 侧 `leaf_search_single_split` 在 `keep_hits_from_one_mature_split` 条件下，挑一个成熟 split 保留完整请求，让缓存键不随移动的时间窗口变化——注释写着"Preserve one mature hit list whose cache key survives a moving time window"。这里的 `keep_hits_from_one_mature_split` 还要求 `request.max_hits > 0 && leaf_search_cache.is_enabled()`，说明这是缓存优化，不是可见性逻辑。

### 第六步：成熟度与状态机正交

`SplitState`（Staged/Published/MarkedForDeletion）决定"能不能被搜"，`SplitMaturity` 决定"还要不要被合并"。两者是完全独立的两条轴：一个 `Published` split 可以同时是 `Mature` 或 `Immature`；`Staged` split 也可以带任意成熟度。搜索侧只过滤 `Published`，合并侧只挑 `Immature`，两条流水线各取所需。把这两个概念混为一谈是最常见的误判——成熟度从来不控制可见性。

### 第七步：排序优先级辅助合并积压

`SortBy::MaturityTimestamp` 用 `maturity_unix_timestamp()` 排序，成熟 split 都是 0 排在最前，未成熟 split 按成熟时刻升序。合并规划器在积压时可以用这个排序优先处理最接近成熟的 split——让它们先完成最后一次合并、变成 `Mature` 退出候选池。这条排序是 `ListSplitsQuery` 的可选能力，与成熟度过滤配合使用。

### 第八步：从配置到判定的完整链路

把整条链串起来：配置里的 `maturation_period` → 合并策略的 `split_maturity(num_docs, _)` → `SplitMetadata.maturity` → metastore 的 `maturity_timestamp` 列 → `ListSplitsQuery.mature` 过滤 → 合并器的 `is_mature(now)` 排除 → 搜索侧的 `is_mature` 下沉。成熟度从配置出发，穿过元数据、数据库、合并与查询四层，每一层都用它做不同的决策，但判定公式始终是 `create_timestamp + maturation_period <= now`。

<figure class="wiki-viz" data-viz="quickwit-maturity-lifecycle" data-kind="step-machine" data-title="成熟度从配置到判定的五步推进：固化周期、写列、过滤合并、下沉查询"></figure>

## 一次操作里数据怎么变

跟踪一个小 split 从创建到成熟，看五个量：`maturity` 字段、`maturity_timestamp` 列、合并候选资格、搜索可见性、搜索缓存路径。

| 步 | 动作 | maturity | 列值 | 合并候选 | 搜索可见 | 缓存路径 |
|---|---|---|---|---|---|---|
| 0 | writer 配置 maturation_period=30s | — | — | — | — | — |
| 1 | 生成小 split（num_docs<target） | `Immature{30s}` | create+30 | 是 | 否（staged） | — |
| 2 | 发布 split | 不变 | 不变 | 是 | 是 | 常规 |
| 3 | 20 秒后查询 | 仍 Immature | create+30 | 是 | 是 | 常规 |
| 4 | 40 秒后查询 | 判定为 Mature | ≤ now | 否 | 是 | 稳定缓存键 |
| 5 | 合并器运行 | 排除 | — | 否 | 是 | — |

### 第 1 步：成熟度在出生时固化

`split_maturity` 根据文档数与配置产出 `Immature{30s}`，写进 `SplitMetadata`。此时 split 还没发布（staged），搜索不可见，但成熟度已经定好——后续改配置不会影响这个 split。

### 第 2 步：发布只改状态，不改成熟度

`publish_splits` 把 split 从 staged 变成 published，搜索可见性打开，但 `maturity` 字段与 `maturity_timestamp` 列都没动。成熟度只随时间推进，不受发布动作影响。

### 第 3 步：20 秒时仍未成熟

`is_mature(now)` 用 `create_timestamp + 30 <= now` 比较，20 秒时为 false。split 仍留在合并候选池里，会被合并器继续挑去和别的小 split 合并。搜索侧下发的 `is_mature` 是 false，不触发稳定缓存键优化。

### 第 4 步：40 秒时跨过阈值

当前时间越过 `create_timestamp + 30`，`is_mature` 返回 true。注意 `maturity` 字段本身仍是 `Immature{30s}`——枚举不"翻转"，只是判定结果随外部时间变了。这正是"成熟度是基于时间的判定"而非"状态字段原地改变"的含义。合并器此刻不再选它；搜索侧下发 `is_mature=true`，若带时间排序且缓存开启，会保留一个成熟 split 的完整请求以稳定缓存键。

### 第 5 步：合并器排除

`merge_operations` 的 `remove_matching_items` 用 `is_mature(now)` 把它从候选里摘掉。这个 split 从此退出合并流水线，一直保持当前大小直到被删除。老 split"安静待着"的现象由此而来。

### 第 6 步：成熟度是只读判定

回看五步，没有一个动作会改写 `maturity` 字段。`create_timestamp` 与 `maturity` 在出生时写入，之后所有组件——SQL 过滤、合并器、搜索规划——都只调用 `is_mature(now)` 读出判定。这让成熟度成为一条可以跨越 metastore、索引节点、搜索节点的只读契约：只要各节点的时钟大致对齐，同一个 split 在任何地方都会得到相同的成熟判定。

## 关键取舍

### 取舍一：成熟周期固化在元数据里 vs. 每次读配置

把 `maturation_period` 写进 split 元数据意味着改配置不影响已有 split，判定完全自包含。代价是配置调整不能立即作用于老 split；收益是同一个 split 在不同节点、不同时刻得到一致的判定——分布式系统里"配置漂移导致判定不一致"是很难查的 bug。

### 取舍二：用绝对时间戳 vs. 相对等待时长

`maturity_timestamp = create_timestamp + period` 是一个绝对时刻，metastore 可以用一列做 `<=` 过滤，合并器可以用 `is_mature(now)` 做纯函数判定。如果改用"距上次合并多久"这种相对量，就得维护额外状态并在每次查询时重算。绝对时间戳让成熟度成为无副作用的判定，便于下推到 SQL 和跨节点传输。

### 取舍三：成熟=退出合并 vs. 成熟=可见

Quickwit 把成熟度绑定到合并策略而非可见性，于是未成熟 split 仍可查、成熟 split 仍可查——查询只看 `SplitState`。这让摄入延迟与后台合并解耦：刚写入的数据立即可查，合并按自己的节奏在后台进行。代价是"成熟"这个词容易被误解为可见性开关，需要在文档和代码注释里反复澄清。

### 取舍四：以文档数短路 vs. 一律等待时间

`split_maturity` 对达到目标文档数的 split 直接返回 `Mature`，跳过时间等待。这让"一次性写满的大 split"不必无谓地待在合并池里；代价是成熟度判定里多了一个文档数分支——同一个 split 的 `maturity` 由生成时的大小决定，而不是纯时间函数。

## 边界与常见误解

**误解一：以为未成熟 split 查不到。** 完全相反。查询只按 `SplitState::Published` 过滤，成熟度不参与可见性判断。未成熟 split 照样在搜索计划里、照样返回结果。

**误解二：以为成熟度会在时间到了之后"翻转"枚举值。** `maturity` 字段不会原地改变。`Immature{period}` 始终写在元数据里，变的是 `is_mature(now)` 的判定结果——一个基于外部时间的纯函数。

**误解三：以为所有 split 都按 maturation_period 等待。** 达到 `split_num_docs_target` 的 split 在 `split_maturity` 里直接返回 `Mature`，不等时间。`NopMergePolicy` 下所有 split 也是 `Mature`。

**误解四：以为成熟度影响查询结果内容。** 它只影响搜索缓存键的选择（时间排序查询保留一个成熟 split 的完整请求），不改变哪些文档命中、不改变打分。未成熟 split 与成熟 split 的收集逻辑完全一样。

**误解五：以为 metastore 逐个调用 is_mature 做过滤。** Postgres 后端用 `maturity_timestamp` 列下推 SQL（`to_timestamp(0)` 或 `<= eval`），不把 split 读进内存再判定。

**误解六：以为毫秒配置精度会完整保留。** `is_mature` 用 `maturation_period.as_secs()` 截断到秒，毫秒以下部分在判定时丢失。`maturation_period_millis` 只是序列化格式。

**误解七：以为 `Mature` split 的 maturity_timestamp 是实际成熟时刻。** 它存的是 0（对应 `to_timestamp(0)`），表示"已经成熟"；只有 `Immature` split 才存 `create_timestamp + period`。SQL 过滤用 `== 0 OR <= eval` 同时覆盖两档。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitMaturity` | Mature / Immature 两档枚举 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `is_mature` | `create_timestamp + period <= now` 判定 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `maturity_unix_timestamp` | 成熟时刻的 Unix 秒，对应 metastore 列 |
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `SortBy::MaturityTimestamp` | 按成熟时刻排序，辅助合并积压 |
| `quickwit/quickwit-metastore/src/metastore/postgres/utils.rs` | `MaturityTimestamp` | 成熟度过滤下推到 SQL |
| `quickwit/quickwit-search/src/lib.rs` | `extract_split_and_footer_offsets` | 成熟度下沉到 `SplitIdAndFooterOffsets` |
| `quickwit/quickwit-search/src/leaf.rs` | `is_mature` | 时间排序缓存键的稳定化条件 |
| `quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs` | `split_maturity` | 文档数短路 + 配置周期 |

## 参考

- [Quickwit 官方仓库](https://github.com/quickwit-oss/quickwit)：`SplitMaturity`、`is_mature`、`StableLogMergePolicy` 等符号的出处。
- [Quickwit Split Format 文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：split 元数据字段与成熟度序列化的说明。
- [Quickwit 合并策略文档](https://quickwit.io/docs/overview/architecture)：对数分级合并与成熟周期的关系。

## 与主核 / AI 的关系

主核的页面淘汰常用"最近访问时间"，Quickwit 的成熟度却是一个出生时固化、只随时间推进的纯函数。五条工程启示：

1. **把判定做成外部时间的纯函数。** `is_mature(now)` 不修改自身状态，便于 SQL 下推、跨节点传输和测试注入，避免分布式判定漂移。
2. **配置要在生成时固化进数据。** 已生成的 split 不随配置变化而改变判定，换来跨节点一致性——这对 agent 共享的可复算状态同样适用。
3. **区分"可见性"与"后台处理资格"两条轴。** `SplitState` 与 `SplitMaturity` 正交，让摄入与合并解耦，读者不会被一个"成熟"词误导。
4. **用绝对时间戳代替相对计时。** 一列 `maturity_timestamp` 就能支撑过滤、排序与判定，省去维护倒计时状态。
5. **短路条件要显式。** 达到目标文档数直接成熟，让"大 split 不进合并池"成为可读的规则，而不是隐式副作用。
