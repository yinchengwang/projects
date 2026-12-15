---
project: chroma
feature: rank-group-by
title: Rank 与 RankedGroupBy：多路打分先融合再按分组各取前列
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/operators/rank.rs
    symbols: [RankDomain, RankProvider, RankInput, RankOutput, RankError]
  - path: rust/worker/src/execution/operators/ranked_group_by.rs
    symbols: [RankedGroupByInput, RankedGroupByOutput, RankedGroupByError, EnrichedRecord, extract_key]
  - path: rust/worker/src/execution/orchestration/rank.rs
    symbols: [RankOrchestrator, RankOrchestratorOutput, initial_tasks, slice_and_select, RankError]
  - path: rust/types/src/execution/operator.rs
    symbols: [RankExpr, Rank, RecordMeasure, GroupBy, Aggregate, Key, Limit]
  - path: rust/worker/src/execution/operators/limit.rs
    symbols: [LimitInput, LimitOutput]
  - path: rust/worker/src/execution/operators/select.rs
    symbols: [Select, SelectInput, SelectOutput]
---

# Rank 与 RankedGroupBy：多路打分先融合再按分组各取前列

## 先讲个场景

你在做一个混合检索接口：一路是稠密向量近邻，一路是稀疏关键词打分，第三路是元数据字段上的加权分数。客户端传进来的不只是一个 `query`，而是一个排序表达式——把三路结果按 `0.5 × 稠密 + 0.3 × 稀疏 + 0.2 × 关键词` 融合，再按 `category` 分组，每组只留分数最低的两条。更要命的是，某些文档根本没有 `category` 字段，它们应该单独成一组，而不是被丢掉。

这时你会遇到三个问题。第一，三路结果各自只返回自己的 top-k，一条文档可能只出现在其中一路，融合时它的缺失分该按多少算？第二，每组的候选数本来就不一样，A 组有 20 条、B 组只有 1 条，`k=2` 时两组各返回几条？第三，融合后的分数低的排前面还是高的排前面——`RankExpr` 里写的是「值」，但下游 `Limit` 与 `Select` 期望的顺序又是什么？

这三个问题在 chroma 里分别由两个算子回答。`Rank` 把一棵 `RankExpr` 表达式树求值成一张分数表，用 `RankDomain` 的 `support` 映射与 `default` 缺省值处理「某路缺席」；`RankedGroupBy` 再把这张表按元数据键聚合成组，每组取 `MinK` 或 `MaxK` 条，最后把所有组摊平、按分数重排。两者串在同一条 `RankOrchestrator` 流水线上，中间还夹着 `Limit` 与 `Select`。这一页就沿 `rank.rs`、`ranked_group_by.rs` 与 `orchestration/rank.rs` 讲清楚这条链：分数是怎么算出来的、缺省值怎么参与运算、分组截断为什么允许每组条数不一致。

## 一句话职责

`RankProvider::eval` 把 `RankExpr` 递归求值成 `RankDomain`（`support: HashMap<u32, f32>` 加 `default: Option<f32>`），`RankExpr::run` 把它转成按 `measure` 升序的 `Vec<RecordMeasure>`；随后 `RankOrchestrator` 视 `GroupBy` 是否激活，决定直接走 `slice_and_select` 还是先派发 `RankedGroupBy` 算子——后者把记录按元数据增广成 `EnrichedRecord`、按 `keys` 分块、每组按 `Aggregate::MinK/MaxK` 截到 `k`，摊平后再次按分数排序。

## 机制是什么

### 表达式树而不是固定打分公式

`RankExpr` 定义在 `chroma_types::operator`，是一棵带十二个变体的枚举：`Absolute`、`Division`、`Exponentiation`、`Logarithm`、`Maximum`、`Minimum`、`Multiplication`、`Knn`、`Subtraction`、`Summation` 与 `Value`，再包一层 `Rank { expr: Option<RankExpr> }`。`expr` 为 `None` 表示「不排序，按内部 offset 自然序」——这时 `RankOrchestrator::initial_tasks` 根本不派发 `Rank`，而是直接派发 `Limit`。也就是说，「排序表达式」在这个系统里是可选的一层，而不是查询的必经步骤。

每个 `Knn` 叶子带三个关键字段：`query`、`key`、`limit`，外加 `default: Option<f32>` 与 `return_rank: bool`。`default` 决定「这一路没返回的文档算多少分」，`return_rank` 决定「用距离值还是用排名序号当分数」。这两个开关解释了为什么融合表达式能表达 RRF（倒数排名融合）之类的策略：把 `return_rank` 打开，叶子值就是 `enumerate()` 出来的下标，再套一层 `Value` 与 `Division` 就能做倒数加权。

### `RankDomain` 把「缺席」变成一等公民

`RankDomain` 只有两个字段：`support` 是一张 `HashMap<u32, f32>`，键是 `offset_id`，值是这一路给该文档的分；`default` 是一个 `Option<f32>`，代表「不在 support 里的文档」的分数，`None` 表示这一路根本不参与其他文档的评估。这套表示法是整个融合语义的核心。

`flat(v)` 造出一个空 support 加 `Some(v)` 的常量域，`map(op)` 对所有 support 值与 default 逐个施加一元函数，`merge(left, right, op)` 是二元运算的关键。合并时它先把两边的键各自收成 `HashSet`，然后按 `(left.default, right.default)` 的四种组合分叉：

- `(Some, Some)`：support 取两边键的**并集**，某个键只在一边出现时用那一边的 default 补位，再对两边的值施加 `op`；合并后的 default 是 `op(left_default, right_default)`。
- `(Some, None)`：只在右边 support 的键上求值，左边缺席用 left_default 补；结果 default 是 `None`。
- `(None, Some)`：对称，只在左边 support 的键上求值。
- `(None, None)`：support 取键的**交集**，双方都必须给值，结果 default 还是 `None`。

这就是前面那个场景的答案：两路都给了 default（比如 0.0）时，缺席文档以 0 分参与融合，因此不会消失；两路都没给 default 时，只有在两路都出现的文档才保留，融合等价于内连接。源码测试 `test_rank_arithmetic_operations` 用的就是后者——两条 `Knn` 叶子都 `default: None`，求 `Summation` 后只剩同时出现在两路里的 offset 1，分数 0.8 + 0.4 = 1.2。

### 叶子按 DFS 顺序消费结果槽

`RankProvider` 持有一个 `knn_result_iter: R`，其中 `R: Iterator<Item = Vec<RecordMeasure>>`。每遇到一个 `Knn` 叶子就调一次 `next()`，取不到就 `unwrap_or_default()` 当空列表。这条约定写在 `RankInput` 的注释里：**传入的 `knn_results` 必须按 Rank 表达式的 DFS 顺序排列**。所以表达式里左右的物理次序不是装饰——它决定第几个结果向量喂给哪片叶子。测试 `test_same_key_sparse_leaves_run_independently` 专门验证：两个 `key` 相同的叶子，只要结果槽是两个不同的向量，就不会被折叠成一次查询。

叶子内部对结果做 `enumerate()`，把下标当 `return_rank = true` 时的分数，否则用 `RecordMeasure.measure`。收集成 `support` 后与表达式给定的 `default` 一起装进 `RankDomain`。`Value(v)` 则永远造一个常量域，用来给 `Multiplication` / `Summation` 提供权重系数。

### `Max/Min` 与 `Sum/Mul` 的折叠起点不同

四元变体都用 `fold` 把子表达式的域两两 `merge`，但初始default不一样：`Maximum` 从 `flat(f32::MIN)` 起，`Minimum` 从 `flat(f32::MAX)` 起，`Multiplication` 从 `flat(1.0)` 起，`Summation` 从 `flat(0.0)` 起。这些起点不是随意写的，而是各运算的单位元：任何值与 `f32::MIN` 取 max 还是自己，与 `f32::MAX` 取 min 还是自己，乘 1 与加 0 同理。因为初始域的 default 是 `Some`，这条折叠让 `Max/Min/Sum/Mul` 在没有对应子表达式时也不会把文档整批丢掉——与 `(None, None)` 的 `Knn` 相加形成鲜明对比。

`Division` 与 `Subtraction` 是二元变体，没有 fold 起点，直接 `merge(eval(left), eval(right), f32::div / f32::sub)`。除零在这里不做保护：`f32::div` 产生 `inf` 或 `NaN`，而 `RecordMeasure` 的 `Ord` 用 `total_cmp` 能给出全序，所以排序不会崩，但 `NaN` 会稳定地排到一端。

### 打开分组才算真正的「每组各取前列」

`RankedGroupBy` 实现的算子是 `chroma_types::operator::GroupBy`，它有两个字段：`keys: Vec<Key>` 与 `aggregate: Option<Aggregate>`。`Aggregate` 又是 `MinK { keys, k }` 与 `MaxK { keys, k }` 两个变体。算子的 `run` 一进来先看快速路径：`aggregate` 不存在、或 `keys` 为空、或 `input.records` 为空，三者满足其一就原样返回输入，连段 reader 都不建。只有三者都成立才进入真正的分组逻辑。

`RankOrchestrator` 侧的判断与这个快速路径一致：`handle(TaskResult<RankOutput, RankError>)` 里只有 `!self.group_by.keys.is_empty() && self.group_by.aggregate.is_some()` 时才派发分组算子，否则直接 `slice_and_select`。换句话说，`GroupBy::is_active()` 这个语义在编排层与算子层各写了一遍，但两处的条件表达式完全同位。

### 元数据水合走两条路

分组需要读每条记录的元数据，而记录可能还在日志里没合拢。`ranked_group_by.rs` 的处理是先把日志物化：`materialize_logs` 把 `input.logs` 变成一组带操作类型的记录，再用 `offset_id → log` 建 `HashMap`。那些不在日志里的 offset_id 走段路径——`RecordSegmentReaderShard::from_segment` 建 reader，`load_id_to_data` 批量预取，`get_data_for_offset_id` 逐条取 `metadata`；缺数据就报 `PhantomRecord(offset_id)`。在日志里的那批则 `hydrate(record_segment_reader.as_ref())` 合并出完整记录，再取 `merged_metadata()`。两条路最终都汇进 `EnrichedRecord { record, metadata }`。

`use_bloom_filter` 的选择与整个 worker 一致：只有 `bloom_filter_manager` 存在且 `input.logs.len() >= mgr.storage_fetch_threshold()` 时才开布隆预检。段还未初始化时 `from_segment` 返回 `UninitializedSegment`，这里不报错而是把 reader 置 `None`——与 `count_records.rs` 遇到同一错误直接走纯日志计数形成对照，因为分组查询在空段上仍可能从日志里拿到全部元数据。

### 分组与截断的四个动作

水合完成后有四个动作，顺序很关键：

1. `enriched_records.sort_by_cached_key(|r| r.extract_key(&self.keys))` —— 先按分组键排序，让相同键的记录相邻。
2. `chunk_by(|a, b| a.extract_key(&self.keys) == b.extract_key(&self.keys))` —— 用 `chunk_by` 切成连续的组`；`extract_key` 对 `Key::MetadataField(field)` 取 `metadata.get(field)`，对 `Key::Score` 取 `Some(MetadataValue::Float(measure as f64))`，其他键返回 `None`。
3. 每组内按 `aggregate` 的键再排一次：`MinK` 用 `sort_by_cached_key(|r| r.extract_key(keys))`，`MaxK` 用 `sort_by_cached_key(|r| Reverse(r.extract_key(keys)))`，然后 `take(*k as usize)`。
4. 所有组的结果 `flat_map` 到一个 `Vec`，最后 `records.sort()` 按分数重排。

第 3 步的 `take(k)` 是「每组条数可以不一致」的直接原因：`k` 是上限而不是定额，A 组有 20 条就截到 2，B 组只有 1 条就只返回 1。`MaxK` 排序里那个 `Reverse` 也很关键——排序键按降序取前 k，等价于按升序取后 k；`k` 大于组内数量时 `take` 自然返回全部，源码测试 `test_min_k_exceeds_group_size` 就把这个行为钉住了。

### 分数顺序与 RecordMeasure 的 Ord

`RankExpr::run` 与 `RankedGroupBy::run` 收尾都用 `sort_unstable()` / `sort()`，两者依赖同一个 `Ord` 实现：`RecordMeasure` 先按 `measure.total_cmp`，再按 `offset_id.cmp` 打破平局。这个值越小越靠前，与「距离越小越相似」的语义一致——测试 `test_rank_with_knn_results` 明确断言排序后第一个元素的 `measure` 是 0.5 而不是 0.9。`PartialEq` 与 `Hash` 则只看 `offset_id`，所以同一个文档在不同分数下仍被视为同一条，去重按 id 而非按分数。

### 为什么最终结果还要过 Limit 与 Select

`RankOrchestrator` 的文档注释把有表达式时的流水线画成 `Rank → RankedGroupBy → Slice by Limit → Select`。`slice_and_select` 用 `self.limit.offset as usize` 做 `skip`，用 `self.limit.limit.unwrap_or(u32::MAX) as usize` 做 `take`。这个 `Limit` 作用在**已经按分排序或分组截断后**的列表上，而不是作用在每路近邻内部——每路的 top-k 在 `Knn` 叶子的 `limit` 字段里定。两层 limit 各管一段：叶子 limit 控制扇出候选量，外层 limit 控制最终返回窗口。

`Select` 再把 `RecordMeasure` 变成对外 payload：它从 `SelectInput` 拿 `records`、`logs`、`blockfile_provider`、`record_segment`、`bloom_filter_manager` 与 `shard_index`，按请求的字段投影出真正的记录内容。收尾 `handle(TaskResult<SelectOutput, SelectError>)` 统计 `pulled_log_bytes`（把 `logs` 里每条 `size_bytes()` 求和），装进 `RankOrchestratorOutput { result, pulled_log_bytes }` 终止编排。运行时状态里没有「这次走了哪个分支」的视图，只能从 orchestrator 的 handler 分派反推。

<figure class="wiki-viz" data-viz="chroma-rg-domain-state" data-kind="collection-state" data-title="RankDomain 的 support 映射与 default 在两路求和时实际装着哪些元素"></figure>

## 数据结构长什么样

### RankInput 与 RankOutput

```rust
pub struct RankInput {
    pub knn_results: Vec<Vec<RecordMeasure>>,
}
pub struct RankOutput {
    pub ranks: Vec<RecordMeasure>,
}
pub struct RankError;  // "Rank error (unreachable)"，错误码 Internal
```

`knn_results` 是「向量的向量」：外层每个元素对应表达式树里的一片 `Knn` 叶子，内层是该叶子返回的一条结果记录。调用方负责按 DFS 顺序摆放，算子自己不校验叶子数与结果槽数是否相等——少了就 `unwrap_or_default()` 补空，多了就静默丢弃后面的槽。这种松耦合让表达式可以复用同一批预计算结果，但也意味着顺序错了不会报错，只会得到一份看起来合理、实则错位的分数表。

`RankOutput` 只有一个 `ranks`，已经按 `measure` 升序。`RankError` 是单元结构体，源码把错误文案写成 `unreachable`——因为求值过程理论上不会失败，真实错误都来自编排层包装的 `LimitError`、`RankedGroupByError`、`SelectError`。

### RankDomain 的四个字段视角

虽然结构体只有 `support` 与 `default` 两个字段，但从运算角度看它有四个视角：

| 视角 | `support` 的角色 | `default` 的角色 | 典型变体 |
|---|---|---|---|
| 常量域 | 空 | `Some(v)` | `Value`、`flat()` 折叠起点 |
| 稀疏域 | 命中文档的分 | `Some(v)` 供缺席文档补位 | `Knn { default: Some(0.0) }` |
| 封闭域 | 命中文档的分 | `None` 表示不参与 outsiders | `Knn { default: None }` |
| 合并域 | 两边键的并/交 | `op` 施于两个 default | `merge()` 的四种分支 |

最容易误解的是第三行：`default = None` 不等于「缺席文档得 0 分」，而是「缺席文档不参与这次运算」。两个 `None` 域做加法时 support 走交集，缺席文档被彻底过滤；一个 `Some` 一个 `None` 时，support 只按 `None` 那边的键建，缺席侧用 `Some` 边的 default 补位，结果 default 变 `None`。这套规则让「内连接」「左连接」「全连接」三种融合语义可以用一个字段表达。

### RecordMeasure：相等按 id，次序按分数

```rust
#[derive(Clone, Copy, Debug)]
pub struct RecordMeasure {
    pub offset_id: u32,
    pub measure: f32,
}
```

三个 trait 实现各说一件事：`PartialEq`/`Eq`/`Hash` 只看 `offset_id`，`Ord`/`PartialOrd` 先 `measure.total_cmp` 后 `offset_id.cmp`。前者让 `HashSet<RecordMeasure>` 按文档去重，后者让 `BinaryHeap` 按分数排序时平局可预测。`total_cmp` 是关键选择——`f32` 的 `PartialOrd` 在 `NaN` 上返回 `None`，不能直接用于 `sort_unstable`；`total_cmp` 给出全序，`NaN`、正负零、无穷都有确定位置。副作用是 `Division` 产生的 `inf`/`NaN` 不会破坏排序，只会落到序列一端。

### RankedGroupByInput：五个依赖加一个分片号

```rust
pub struct RankedGroupByInput {
    pub records: Vec<RecordMeasure>,
    pub logs: FetchLogOutput,
    pub blockfile_provider: BlockfileProvider,
    pub record_segment: Segment,
    pub bloom_filter_manager: Option<BloomFilterManager>,
    pub shard_index: u32,
}
pub struct RankedGroupByOutput {
    pub records: Vec<RecordMeasure>,
}
```

`records` 是上游 `RankOutput.ranks`，注释明确写着「already sorted by score ascending」——分组算子信任这个前提，最后 `records.sort()` 只是恢复摊平后的全局次序，不会重新计算分数。`logs` 与 `record_segment` 分别覆盖未合拢与已合拢两块数据，`shard_index` 决定读记录的哪个分片。输出与输入类型相同，都是 `Vec<RecordMeasure>`，所以 `RankedGroupBy` 可以直接串在 `Rank` 后面而不用转换。

### EnrichedRecord 与 Key 的取值

`EnrichedRecord` 把一条 `RecordMeasure` 和一张 `HashMap<String, MetadataValue>` 绑在一起。`extract_key(&[Key])` 返回一个 `Vec<Option<MetadataValue>>`：

| Key 变体 | 取值来源 | 缺失时 |
|---|---|---|
| `Key::MetadataField(field)` | `metadata.get(field).cloned()` | `None`，单独成组 |
| `Key::Score` | `Some(MetadataValue::Float(measure as f64))` | 永不缺失 |
| 其他 | 注释写「validation prevents them」 | `None` |

`f32 → f64` 的转换是精确的，`measure` 原本就是 `f32`，装进 `MetadataValue::Float` 不会引入表示误差。但比较时用的是 `Vec<Option<MetadataValue>>` 的字典序，`None` 与 `Some` 的相对次序决定缺失组排在前面还是后面——测试 `test_missing_group_key` 显示 `optional_category` 缺失的 offset 7 单独成组并被保留，而不是被丢弃。

### GroupBy 与 Aggregate 的配置面

```rust
pub struct GroupBy {
    pub keys: Vec<Key>,
    pub aggregate: Option<Aggregate>,
}
pub enum Aggregate {
    MinK { keys: Vec<Key>, k: u32 },
    MaxK { keys: Vec<Key>, k: u32 },
}
```

注意 `keys` 出现两次：外层 `GroupBy.keys` 是分组维度，内层 `Aggregate.keys` 是组内排序维度。两者可以完全不同——按 `category` 分组、按 `priority` 取最小，测试 `test_aggregate_by_metadata_min` 就是这个用法；也可以内层用 `Key::Score`，表示「每组保留分数最低的 k 条」。`k` 是 `u32`，在 `take(*k as usize)` 处转 `usize`；组内不足 k 条时全部保留。

### RankOrchestrator 的状态字段

`RankOrchestrator` 持有 `context`、`blockfile_provider`、`queue` 三个编排参数，输入侧有 `knn_filter_output`、`knn_results`、`rank`、`group_by`、`limit`、`select`，集合侧有 `collection_and_segments`、`bloom_filter_manager`、`shard_index`，最后是可变状态 `result_channel: Option<Sender<Result<RankOrchestratorOutput, RankOrchestratorError>>>`。没有额外的「当前阶段」字段——流水线推进完全靠 `Handler<TaskResult<...>>` 的不同实现分派，阶段信息编码在类型系统里而不是状态字段里。

<figure class="wiki-viz" data-viz="chroma-rg-branch-matrix" data-kind="matrix-grid" data-title="RankDomain::merge 四种 default 组合与 GroupBy 激活条件的判定矩阵"></figure>

## 怎么实现的

### 第一步：RankProvider::eval 递归下降

`eval(&mut self, expr: RankExpr) -> RankDomain` 是一个完整的模式匹配。`Absolute` 与 `Exponentiation` / `Logarithm` 走 `self.eval(*expr).map(f32::abs / f32::exp / f32::ln)`，是一元递归；`Division` 与 `Subtraction` 走 `RankDomain::merge(self.eval(left), self.eval(right), op)`，是二元递归；四元变体用 `fold` 逐个子表达式合并；`Value(v)` 是递归终点，返回 `flat(v)`。

递归顺序就是前面说的 DFS 顺序：`Summation(vec![A, B])` 先求值 A（消费 `knn_results[0]`），再求值 B（消费 `knn_results[1]`）。如果表达式里同一个 `Knn` 写了两遍，它会消费两个不同的结果槽——这是 `test_same_key_sparse_leaves_run_independently` 验证的行为，而不是 bug。

### 第二步：Knn 叶子的分数选择

```rust
let support = self
    .knn_result_iter
    .next()
    .unwrap_or_default()
    .into_iter()
    .enumerate()
    .map(|(index, RecordMeasure { offset_id, measure })| {
        (offset_id, if return_rank { index as f32 } else { measure })
    })
    .collect();
RankDomain { support, default }
```

`enumerate()` 的下标从 0 开始，所以 `return_rank = true` 时最优结果得 0 分、次优得 1 分——与「分数越小越好」一致。`limit` 字段在这段代码里没有出现：它已经在上游 `KnnOrchestrator` 里用来截断每路结果了，`Rank` 只负责消费已经截断好的向量。想让某路多出候选，要改叶子的 `limit` 并重新跑检索，而不是在融合阶段补。

### 第三步：merge 四种分支的键集合

`merge` 的两个 `HashSet` 只用于 `(Some, Some)` 与 `(None, None)` 两条路：前者取 `&left_base | &right_base`，后者取 `&left_base & &right_base`。中间两条路不需要集合运算——`(Some, None)` 直接遍历 `right.support`，`(None, Some)` 直接遍历 `left.support`，因为只有一侧有「全域默认分」，另一侧的 support 才是有效域。漏看这一点会以为四种分支都能写成同一个并集公式，进而把 `(None, None)` 的语义写错。

`(None, None)` 分支里用了 `filter_map`，对交集中的每个 id 分别 `left.support.get(&id)?` 与 `right.support.get(&id)?`——虽然按集合定义两边都该有值，但写 `?` 是一种防御：任何一边缺失就跳过该 id，不 panic。

### 第四步：run 输出升序列表

`RankExpr::run` 先 `input.knn_results.clone()`，用 `into_iter()` 造 `RankProvider`，`eval(self.clone())` 得到域，再把 `support.into_iter()` 映射成 `RecordMeasure { offset_id, measure }`，`sort_unstable()` 后返回。`default` 在这里被丢弃——它只参与运算，不作为一条虚构记录进入结果。这个细节很重要：一个 `flat(0.0)` 的常量域与一个空 `knn_results` 相加，结果 support 为空，最终 `ranks` 为空，不会出现一条 id 为 0 的幽灵记录。

`RankError` 的文案写的是 `unreachable`，错误码 `Internal`。整个 `run` 没有 `?` 传播的错误路径，唯一可能失败的是外部算子——`RankOrchestratorError` 通过 `#[from]` 把 `LimitError`、`RankedGroupByError`、`SelectError`、`ChannelError`、`PanicError`、`RecvError` 汇总，并给 `Aborted` 单独映射 `ResourceExhausted`。

### 第五步：编排层的三分支入口

`initial_tasks` 只看一件事：`self.rank.clone().expr` 是否 `Some`。

- `Some(expr)`：把 `expr` 本身当算子 `wrap`，输入 `RankInput { knn_results: self.knn_results.clone() }`。`RankExpr` 直接实现 `Operator<RankInput, RankOutput>`，不需要额外的 operator 包装类型。
- `None` 且走 limit 路径：`wrap(Box::new(self.limit.clone()), LimitInput { logs, blockfile_provider, record_segment, log_offset_ids, compact_offset_ids, bloom_filter_manager, shard_index })`。`log_offset_ids` 与 `compact_offset_ids` 来自 `KnnFilterOutput.filter_output`——这是过滤先行留下的两张掩码。

`Limit` 的输出不是 `Vec<RecordMeasure>` 而是 `LimitOutput { offset_ids: RoaringBitmap }`，`handle(TaskResult<LimitOutput, LimitError>)` 把它 `enumerate()` 成 `RecordMeasure { offset_id, measure: rank_position as f32 }`，再交给 `select`。这条无表达式路径的分数就是「在过滤后虚拟段里的位序」，与有表达式路径的真实距离值不同源，但下游 `Select` 与 `Limit` 完全复用。

### 第六步：Rank 完成后是否分组

`handle(TaskResult<RankOutput, RankError>)` 判断 `!self.group_by.keys.is_empty() && self.group_by.aggregate.is_some()`。为真则 `wrap(Box::new(self.group_by.clone()), RankedGroupByInput { records: output.ranks, logs, blockfile_provider, record_segment, bloom_filter_manager, shard_index })`；为假则 `self.slice_and_select(output.ranks, ctx)`。两条路最终都汇到 `slice_and_select`，区别只在中间多不算一次分组。

`handle(TaskResult<RankedGroupByOutput, RankedGroupByError>)` 更简单：拿到 `output.records` 直接 `slice_and_select`。分组算子的输出已经全局按分排序，这里不再做二次排序。

### 第七步：分组算子的元数据水合顺序

`run` 里先并行建两个 reader：`record_segment_reader_fut` 与 `metadata_segment_reader_fut` 通过 `tokio::try_join!` 并发执行。记录段 reader 建好后顺手 `reader.count().await` 拿到段内记录数；元数据段 reader 用于后面读 `sparse_index_readers`。这一步的顺序有讲究——`materialize_logs` 需要记录段 reader，所以必须先拿到它；而元数据 reader 与日志无关，可以并发。

接着 `plan.use_bloom_filter` 按阈值决定，然后 `materialize_logs(&record_segment_reader, input.logs.clone(), None, &plan)`。第三个参数传 `None` 表示不做额外投影——分组只需要元数据，不需要向量。物化结果按 `get_offset_id()` 建映射，再把 `input.records` 切成「在段里」与「在日志里」两批：判断条件是 `!offset_id_to_log.contains_key(&record.offset_id)`。

段那批走 `load_id_to_data` 批量预取后逐条 `get_data_for_offset_id`，日志那批走 `log.hydrate(...)` 后取 `merged_metadata()`。两批都 push 进 `enriched_records`，顺序是先段后日志——但后面马上要按分组键重排，所以这个先后只影响组内平局时的相对位置。

### 第八步：chunk_by 与两种截断

`sort_by_cached_key` 用缓存过的键排序，避免每个比较都重新算 `extract_key`——parse 一个 `MetadataValue` 向量不便宜，这个优化在高候选量时很关键。`chunk_by` 把排序后的切片按相邻键相等切块，每块是一个组。

`Aggregate::MinK` 分支里 `group_vec.sort_by_cached_key(|record| record.extract_key(keys))` 按内层键升序，再 `take(k)`；`MaxK` 分支套 `Reverse(...)` 按降序，再 `take(k)`。`take` 是惰性迭代器，不会提前分配 k 个元素的缓冲。最后 `flat_map` 把所有组的存活记录摊平，`records.sort()` 恢复全局分数升序——这一步让「分组返回」看起来和普通排序返回没有区别，调用方拿到的始终是一条按分数排好的列表。

### 第九步：limit 与 select 收尾

`slice_and_select` 的 `skip(offset).take(limit)` 作用在分组摊平后的列表上。`offset` 默认 0，`limit` 为 `None` 时取 `u32::MAX`——源码用 `limit.unwrap_or(u32::MAX) as usize`，在 64 位平台上这是一个极大的 `usize`，等于不截断。`Select` 随后按请求的字段从段或日志投影出 payload，它的 `Operator` 实现在 `select.rs`，输入侧还带 `logs` 与 `bloom_filter_manager`，所以投影阶段仍可能读布隆过滤器。

终止时 `pulled_log_bytes` 用 `logs.iter().map(|(l, _)| l.size_bytes()).sum()` 计算。这个字段承载的是「这次结果里有多少日志字节被拉上来」，与前面 `LogFetchOrchestrator` 的三态响应里的进度概念不同——它是计费与观测用的量，不是控制流的一部分。

### 第十步：错误传播与资源耗尽

`RankOrchestratorError` 的 `Aborted` 变体在 `From<TaskError<E>>` 里由 `TaskError::Aborted` 转来，`code()` 返回 `ResourceExhausted`。`Panic` 走 `ErrorCodes::Aborted`，`Result(_)`（oneshot `RecvError`）走 `Internal`。`ok_or_terminate` 是 `Orchestrator` trait 提供的通用方法：任务失败时终止整个编排并把错误送到 result channel，不会让后续算子拿到半成品。这条纪律让 `Rank → RankedGroupBy → Limit → Select` 四段任何一段失败都能统一收口，而不是各写各的错误返回。

<figure class="wiki-viz" data-viz="chroma-rg-pipeline-steps" data-kind="step-machine" data-title="RankOrchestrator 从 initial_tasks 到 Rank、RankedGroupBy、Limit、Select 的逐步状态变化"></figure>

## 一次操作里数据怎么变

把前面那个混合检索场景落到具体数字。假设稠密路返回三条记录，稀疏路返回两条，融合表达式是 `Summation([Multiplication([dense, Value(0.5)]), Multiplication([sparse, Value(0.5)])])`，两片叶子都 `default: Some(0.0)`；`GroupBy.keys = [category]`，`Aggregate::MinK { keys: [Score], k: 2 }`；`limit.offset = 0`、`limit.limit = Some(3)`。

| 阶段 | 数据形态 | 关键字段变化 |
|---|---|---|
| 输入 | `knn_results = [[{id:1,m:0.2},{id:2,m:0.4},{id:3,m:0.6}], [{id:2,m:0.1},{id:4,m:0.3}]]` | 外层两个槽对应两片叶子，按 DFS 排 |
| 稠密叶 | `support={1:0.2,2:0.4,3:0.6}, default=Some(0.0)` | 分数先乘 0.5，得 `{1:0.1,2:0.2,3:0.3}` |
| 稀疏叶 | `support={2:0.1,4:0.3}, default=Some(0.0)` | 乘 0.5 得 `{2:0.05,4:0.15}` |
| Summation | `support={1:0.1,2:0.25,3:0.3,4:0.15}, default=Some(0.0)` | 键取并集；id 1/3 用稀疏 default 0，id 4 用稠密 default 0 |
| run 输出 | `ranks=[{1,0.1},{4,0.15},{2,0.25},{3,0.3}]` | `sort_unstable()` 按 measure 升序 |
| 水合 | `EnrichedRecord` 四条，metadata 各带 `category` | id 4 缺 category，`extract_key` 返回 `None` |
| 分组 | `A:{1,2}`、`B:{3}`、`None:{4}` | `sort_by_cached_key` 后 `chunk_by` |
| 截断 | `A→[{1,0.1},{2,0.25}]`、`B→[{3,0.3}]`、`None→[{4,0.15}]` | 每组 `take(2)`，B 组只有 1 条 |
| 摊平重排 | `[{1,0.1},{4,0.15},{2,0.25},{3,0.3}]` | `records.sort()` 恢复全局分数序 |
| Limit | `skip(0).take(3)` → 前三条 | id 3 被截掉 |
| Select | 输出 payload，`pulled_log_bytes` 记为日志字节和 | 只剩 3 条对外记录 |

这张表里最值得停一下的是 Summation 那一行：id 1 与 id 3 没出现在稀疏路，但因为稀疏叶的 `default` 是 `Some(0.0)`，它们以 0 分参与了加法，最终分数只是被乘了 0.5；id 4 没出现在稠密路同理。如果把两片叶子的 `default` 都改成 `None`，`Summation` 会走「并集 + 双方补位」的 `(Some, Some)` 分支不再成立，转成 `(None, None)` 的交集分支，结果只剩 id 2 一条——融合从「并集加权」变成「内连接」。这是同一个表达式只改一个字段就得到的完全不同的检索语义。

分组那一行则是「每组条数可以不一致」的现场：B 组只有 id 3 一条，`take(2)` 不会凭空造一条；`None` 组（缺 category 的 id 4）独立存在，不会被并进 A 或 B。摊平后的全局重排让最终输出看起来仍是一条普通 Top-k 列表——调用方拿到的是 `[1, 4, 2]`，看不出背后分过三组。

再往细处看，水合那一步还藏着一条容易被忽略的分支。`RankedGroupByInput.records` 里的四条 offset_id 未必都在段里：id 1/2/3 可能已经随上一次 compaction 合进记录段，id 4 却还停留在未合拢的日志里。算子先用 `materialize_logs` 把日志按 offset_id 建成映射，再把记录切成「段内」与「日志内」两批——判断条件就是 `!offset_id_to_log.contains_key(&record.offset_id)`。段内那批靠 `load_id_to_data` 一次性预取、再逐条 `get_data_for_offset_id` 读元数据，任一条找不到就报 `PhantomRecord(offset_id)`；日志那批则 `hydrate` 后取 `merged_metadata()`。两条路得到的 `HashMap<String, MetadataValue>` 形状完全一致，所以后面的 `extract_key` 根本不关心元数据来自段还是日志——这正是「写入即可查」在分组路径上的落地方式，和前面几页讲的日志近邻路共用同一个前提。

最后要注意分数在这个全程里一次都没被重算。入参 `ranks` 的 measure 是从 `RankDomain.support` 搬过来的，分组时 `Key::Score` 只是把同一个 measure 读出来当组内排序键，摊平后的 `records.sort()` 用的还是 `RecordMeasure` 那个「先 measure.total_cmp 再 offset_id」的 `Ord`。整个流水线里唯一产生新分数的地方是 `RankExpr::eval`，而它发生在水合之前——所以「先算分、再取元数据、最后只重排不重算」是这条链不可颠倒的顺序。

## 关键取舍

**用 `default: Option<f32>` 而不是固定零值。** 一个 `Option` 同时表达了「缺席者得几分」与「缺席者是否参与」两件事。好处是三种连接语义（并集补零、左/右受限、交集内连接）共用一个字段；代价是四种合并分支必须手写，漏掉一种就会在特定配置下把文档整批丢掉。源码用四个测试把主要分支钉住，但 `(Some, None)` 与 `(None, Some)` 的对称性只靠代码视觉对称保证。

**结果槽按 DFS 顺序隐式对齐。** 表达式不携带槽位编号，靠「第 n 个 `Knn` 叶子消费第 n 个结果向量」约定对齐。这让表达式结构极简、可以直接 `serde` 序列化成 proto 来回传；代价是调用方必须自己保证顺序，且顺序错时不会报错——只会得到一份错位但看起来正常的分数表。前面几页讲 Knn 扇出时已经看到 `try_join_all` 保持了查询顺序，这个约定正是从那里传下来的。

**分组在排序之后、limit 之前。** 这个位置让 `k` 作用于「融合后的每组」而不是「每路的原始候选」，也保证外层 limit 能看到完整的分组结果。代价是水合阶段要回头读段与日志拿元数据——`Rank` 本身只读近邻结果，分组算子却要重新建两个 reader。把分组提前到过滤阶段会更省，但那样拿到的是未打分记录，无法按分数取前列。

**MinK 与 MaxK 共用一套排序框架，靠 `Reverse` 翻转。** 只写一份 `sort_by_cached_key` + `take` 逻辑，MaxK 包一层 `Reverse` 就够。代价是「MaxK 返回高分还是低分」这件事需要读 `RecordMeasure` 的 `Ord` 才能确定——代码表面看是「取最小 k 个键」，但键被反转了。配 `Key::Score` 时 MinK 保留最优 k 条，MaxK 保留最差 k 条，语义全靠这层反转。

**外层 limit 用 `u32::MAX` 表示不限制。** 不引入 `Option<usize>`，配置面保持一个数字。代价是 `u32::MAX` 在 32 位平台上等于 `usize::MAX`，在 64 位平台上远小于 `usize::MAX`——理论上存在「结果超过 42 亿条时被截断」的天花板，实践中远达不到。

## 边界与常见误解

**误解一：以为 `RankExpr::Knn` 的 `limit` 在融合阶段生效。** 它不在 `rank.rs` 里用，而是上游 `KnnOrchestrator` 用来截每路候选的。`Rank` 只消费已经截好的 `knn_results`；想在融合阶段多要候选，必须改叶子 `limit` 重跑检索。

**误解二：以为 `default: None` 等于「缺席文档得 0 分」。** 它等于「缺席文档不参与」。两片 `default: None` 的叶子相加走 `(None, None)` 分支，support 取键的交集，只在两路都出现的文档才保留。要「缺席得 0 分」必须显式写 `default: Some(0.0)`。

**误解三：以为 `MaxK` 返回分数最高的 k 条。** 当内层聚合键是 `Key::Score` 时恰恰相反：`MaxK` 对 `Reverse(extract_key)` 排序取前 k，等价于对分数降序取前 k，也就是保留分数最大（最差）的 k 条；`MinK` 才是保留最小（最优）的 k 条。想「每组留最好的」要用 `MinK { keys: [Key::Score] }`。

**误解四：以为每组的返回条数固定等于 k。** `take(k)` 是上限不是定额。组内不足 k 条就全部返回，源码测试 `test_min_k_exceeds_group_size` 用 k=10、每组 3 条，输出 9 条而不是 30 条。

**误解五：以为缺元数据的文档会被丢弃。** `extract_key` 对 `Key::MetadataField` 取不到值时返回 `None`，`None` 是一个合法的组键，`chunk_by` 会把这些文档单独成组。测试 `test_missing_group_key` 里 offset 7 缺 `optional_category`，仍作为独立组被返回。

**误解六：以为 `RankError` 承载了主要失败原因。** 它是 `unreachable` 的单元结构体，真正会失败的是编排层包装的 `LimitError`、`RankedGroupByError`（含 `PhantomRecord`、`UninitializedSegment`）与 `SelectError`。`RankOrchestratorError` 才是对外的错误汇总面。

**误解七：以为 `RankDomain::merge` 的 `(Some, None)` 与 `(None, Some)` 对称地保留两边全部键。** 它们只保留 `None` 那一侧的 support 键，另一侧缺席文档用 `Some` 的 default 补位；结果 default 是 `None`，后续再与其他域合并时会转成交集语义。这个非对称性在多于两个操作数的 `Summation` 里会级联。

**误解八：以为分组后还需要重新算分。** `RankedGroupBy` 全程只搬运 `RecordMeasure.measure`，不重算。`extract_key` 里的 `Key::Score` 只是把已有 measure 读出来当组内排序键，最终 `records.sort()` 依赖的还是同一个值。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/operators/rank.rs` | `RankDomain` / `merge` | 分数域的 support/default 表示与四种合并分支 |
| `rust/worker/src/execution/operators/rank.rs` | `RankProvider` / `eval` | 表达式树递归求值，Knn 叶子按 DFS 消费结果槽 |
| `rust/worker/src/execution/operators/rank.rs` | `RankInput` / `RankOutput` | 输入是结果向量，输出是升序 RecordMeasure 列表 |
| `rust/types/src/execution/operator.rs` | `RankExpr` / `Rank` | 十二个表达式变体与可选排序表达式包装 |
| `rust/types/src/execution/operator.rs` | `RecordMeasure` | 相等按 id、次序按 measure.total_cmp 的双 trait 实现 |
| `rust/types/src/execution/operator.rs` | `GroupBy` / `Aggregate` / `Key` | 分组维度、MinK/MaxK 聚合键与取值来源 |
| `rust/worker/src/execution/operators/ranked_group_by.rs` | `EnrichedRecord` / `extract_key` | 元数据增广与分组/排序键的提取 |
| `rust/worker/src/execution/operators/ranked_group_by.rs` | `RankedGroupByInput` / `RankedGroupByOutput` | 输入带段与日志依赖，输出仍为升序记录列表 |
| `rust/worker/src/execution/orchestration/rank.rs` | `RankOrchestrator` / `initial_tasks` | 有表达式走 Rank、无表达式走 Limit 的分叉 |
| `rust/worker/src/execution/orchestration/rank.rs` | `slice_and_select` | skip(offset).take(limit) 后交给 Select |
| `rust/worker/src/execution/operators/limit.rs` | `LimitInput` / `LimitOutput` | 无表达式路径的位序输出 RoaringBitmap |
| `rust/worker/src/execution/operators/select.rs` | `Select` / `SelectInput` | 按请求字段从段或日志投影出最终 payload |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rank.rs`、`ranked_group_by.rs` 与 `orchestration/rank.rs` 是本页所有符号的出处。
- [Chroma 官方文档：Search 与返回结果](https://docs.trychroma.com/docs/collections/read)：排序表达式与分组查询的用户侧行为。
- [Reciprocal Rank Fusion 论文（arXiv:2203.00780）](https://arxiv.org/abs/2203.00780)：`return_rank` 打开后按排名序号融合的动机与性质。

## 与主核 / AI 的关系

主核的查询执行也有「排序 + 分组 + 截断」三段，但把分组与聚合做成 SQL 语义的一等公民，rank 只是 `ORDER BY` 的一个比较器。Chroma 的做法相反：把排序做成一棵可序列化的表达式树，分组是排在后面的可选算子。这对 agent 工程有三条启示。

其一，**缺省值语义要显式化成数据而不是约定**。`RankDomain.default: Option<f32>` 用三位状态（Some 值、None、support 覆盖）表达「缺席者怎么算」，比散落在各算子里的 `unwrap_or(0.0)` 可审计得多。让 agent 生成融合逻辑时，应该要求它先定义缺席语义再写运算。

其二，**顺序约定要写进类型或测试**。`knn_results` 按 DFS 顺序对齐是个隐式契约，顺序错了不会报错。凡是有这类约定，就该在测试里像 `test_same_key_sparse_leaves_run_independently` 那样钉一个「两个相同 key 的叶子不折叠」的用例，否则重构一次就悄悄错位。

其三，**上限不是定额**。分组 `take(k)` 在组不足时返回少量结果，这与很多 agent 默认的「每组必须凑够 k」直觉相反。把这种语义写进接口文档并在返回结构里保留每组计数，能让上层判断「是数据少还是检索漏了」。

其四，**阶段信息编码在类型里比编码在状态字段里更稳**。`RankOrchestrator` 没有「当前阶段」字段，靠四个 `Handler<TaskResult<...>>` 实现区分流水线位置。这种写法让非法跳转在编译期就无法表达，代价是调试期看不到一个可查询的阶段名——运行期透明性要靠外部观测补。
