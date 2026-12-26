---
project: tantivy
feature: metric-aggregations-share-one-stats
title: "三条单值聚合几乎一模一样：两个入参（字段名与缺失值）、一个只装着中间统计的中间结果，最终化时各取统计里的一个字段；以及那个「缺失值」其实是策略而非常量"
page_type: feature
schema_version: 2
refs:
  - path: src/aggregation/metric/count.rs
    symbols: [CountAggregation, field, missing, from_field_name, field_name, IntermediateCount, from_stats, merge_fruits, finalize, deserialize_option_f64, SegmentStatsCollector]
  - path: src/aggregation/metric/min.rs
    symbols: [MinAggregation, field, missing, from_field_name, field_name, IntermediateMin, from_stats, merge_fruits, finalize, deserialize_option_f64, SegmentStatsCollector]
  - path: src/aggregation/metric/stats.rs
    symbols: [IntermediateStats, count, sum, min, max, avg, merge_fruits, finalize]
  - path: src/directory/directory_lock.rs
    symbols: [Lock, filepath, is_blocking, INDEX_WRITER_LOCK, META_LOCK]
  - path: src/directory/mod.rs
    symbols: [GarbageCollectionResult, deleted_files, failed_to_delete_files, ManagedDirectory, MmapDirectory, WritePtr]
---

# 三条单值聚合几乎一模一样：两个入参（字段名与缺失值）、一个只装着中间统计的中间结果，最终化时各取统计里的一个字段；以及那个「缺失值」其实是策略而非常量

## 先讲个场景

要回答「这些命中里某列的最小值」或「某列有几个值」。**这两条聚合的实现几乎逐行相同**——**因为它们最终都读同一份「中间统计」。

**而那份统计里有五个字段**（计数、和、最小、最大、平均）——**三条单值聚合各取其中一个。**


第二层麻烦是**「文档里这个字段可能没有值」**：统计若把它当零、最小值就永远可能是零。

**两条聚合、同一份统计。**

**一句概括：入参同形、中间同源、最终各取一项。**

**两条几乎一样的类型，合起来只差一个关键字。**

**这一页不展开那些共用统计的累加细节。**

**下面只读计数与最小这两条。**

**两件事：一个是「取哪个量」、一个是「缺值怎么办」。**

**两者都在那两个结构上。**

**一句介绍它们共用的那份统计，一句介绍那个缺失值参数。**

**两者都在同一份配置里。**
## 一句话职责

`CountAggregation` 与 `MinAggregation` 都是「`field: String` + `missing: Option<f64>`」两个字段；它们的中间结果 `IntermediateCount`/`IntermediateMin` **都只有一个私有的 `stats: IntermediateStats`**；`merge_fruits` 都转给那份统计、`finalize` 各取 `count`（转浮点）或 `min`。

## 机制是什么

### 两条聚合的入参完全同形

```
pub struct CountAggregation {
    pub field: String,
    #[serde(default, deserialize_with = "deserialize_option_f64")]
    pub missing: Option<f64>,
}
```

**`MinAggregation` 的字段与注解一字不差**——**只差类型名。

**那条 `deserialize_option_f64` 是一个自定义反序列化器**——**它允许 JSON 里把 `missing` 写成字符串（如 `"10.0"`），而普通的 `Option<f64>` 只接受数字。** **注释里给的例子正是 `{ "field": "my_numbers", "missing": "10.0" }`**。

**`#[serde(default)]` 让这个字段缺省时为 `None`**——**于是「不写 missing」与「写 null」在解析上不同、但结果都是「忽略缺值」。

**而它们各有一个 `from_field_name(String)` 构造**——**`missing` 置 `None`**。**这条让「只想算字段、不管缺值」有一种短路径。

<figure class="wiki-viz" data-viz="tantivy-f30-metric-share-one-stats" data-kind="flow-chart" data-title="三个聚合共用一份中间统计"></figure>

<figure class="wiki-viz" data-viz="tantivy-f30-missing-widened-parse" data-kind="matrix-grid" data-title="那条宽容的解析：输入可以是字符串"></figure>

### 中间结果只有一个字段

```
pub struct IntermediateCount { stats: IntermediateStats }
impl IntermediateCount {
    pub(crate) fn from_stats(stats: IntermediateStats) -> Self { Self { stats } }
    pub fn merge_fruits(&mut self, other: IntermediateCount) { self.stats.merge_fruits(other.stats); }
    pub fn finalize(&self) -> Option<f64> { Some(self.stats.finalize().count as f64) }
}
```

**三处都只是「转给那份统计」**——`from_stats` 包一层、`merge_fruits` 转发、`finalize` 取字段。

**`MinAggregation` 的 `finalize` 就是 `self.stats.finalize().min`**——**`count` 那条多一个 `as f64` 的转换**（因为 `count` 是 `u64`）。

**于是「中间结果」这一层没有自己任何状态**——**它只是给「那份统计」套一个名字。

**`from_stats` 是 `pub(crate)` 的**——**外面不能直接包**；**`merge_fruits` 与 `finalize` 是 `pub` 的**。

### 那份统计有五个字段

`IntermediateStats` 的五个 `pub` 字段：`count: u64`、`sum: f64`、`min: Option<f64>`、`max: Option<f64>`、`avg: Option<f64>`。

**五个里三个是 `Option`**——**「最小/最大/平均」在没有任何值时是无意义的。** **而 `count` 与 `sum` 有确定的零元**（0 与 0.0）。

**于是「空集合」这件事在那三个 `Option` 里显式表达、而不会混成 0。**

**`avg` 也是 `Option` 而不是 `sum / count`**——**因为它要处理 `count == 0` 的情形（除零）。

### `Option<f64>` 与「缺失值」这个词的两层意思

**第一层是「这个字段可以没有」**（`missing` 本身是可选）。

**第二层是「文档里这个字段没有值时怎么办」**——**默认忽略、也可以当成某个数。** **注释把这个意思写清了，而字段名 `missing` 只表达第一层。**

**于是「读这个字段名」不足够，要看注释才知道它是一份策略。**


把这两层放在一起看，这一页的主题是**「三条聚合只差一个投影」**：入参同形、中间同源、最终化各取一项。

`IntermediateStats` 的五个字段里两个是累计量、三个是极值或平均——**两类量的合并规则不同。**

`deserialize_option_f64` 这个名字里带 `option`——**它处理的是「可选的」那一侧、不是「浮点」那一侧。**

`MinAggregation` 与 `CountAggregation` 的文档块都带一节「JSON 格式」与一段代码块——**两个文件因此各长出几分相似的注释。**
## 数据结构长什么样

### 两条聚合的类型对照

| 项 | `CountAggregation` | `MinAggregation` |
|---|---|---|
| 字段 | `field: String` | 同 |
| 缺失值 | `missing: Option<f64>` | 同 |
| 派生 | `Clone, Debug, PartialEq, Serialize, Deserialize` | 同 |
| JSON 键 | `"value_count"` | `"min"` |

**唯一可见的差别是文档里的 JSON 键名**——**`"value_count"` 与 `"min"`**。**类型本身完全同形。**

**这解释了「为什么它们各占一个文件」**：**各自有一个 JSON 名字与一个「取哪一项」的最终化。

### `GarbageCollectionResult` 的两个列表

`directory/mod.rs` 里另一个小结构：

```
pub struct GarbageCollectionResult {
    pub deleted_files: Vec<PathBuf>,
    pub failed_to_delete_files: Vec<PathBuf>,
}
```

**两个列表各记一类文件**：**真的删掉的** 与 **想删但删不掉的**。

**注释点明第二条的来源**：**Windows 上删一个被映射的文件是禁止的**；**若还有 searcher 持着它、也删不掉。** **而它说「这不算 bug、下一轮 GC 会再试」。

**于是「失败」在这里不表示错误、只表示「这一轮没成」。** **这条与「删文件失败要报错」的直觉相反。**

### `WritePtr` 是一个类型别名、不是结构

```
pub type WritePtr = BufWriter<Box<dyn TerminatingWrite + Send + Sync>>;
```

**三层**：一个带缓冲的写者、包着装箱的 trait 对象、那个对象要能跨线程且必须「终止时收尾」（`TerminatingWrite`）。

**`Send + Sync` 两条约束让它可以跨线程用。**

### `Lock` 的两个字段与两把全局锁

| 锁 | 文件 | `is_blocking` |
|---|---|---|
| `INDEX_WRITER_LOCK` | `.tantivy-writer.lock` | `false` |
| `META_LOCK` | `.tantivy-meta.lock` | `true` |

**两把锁一个不阻塞、一个阻塞**——**`Lock` 结构只有 `filepath` 与 `is_blocking` 两个 `pub` 字段。**

**`Lazy` 让它们首次使用时才构造**——**于是「一个从不写索引的进程」不会创建那两把锁的常量。**

**本页只列这两个字段与两个实例；它们的语义在 `f05` 与 `f26` 里讲透了**，这里不重复。


### 三条聚合的「派生清单」一字不差

**`#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]`** 出现在两个类型上——**四条派生。**

**`PartialEq` 让两份配置能直接比较**——**于是「设置有没有变」可以靠一次相等判断。** **`Serialize` 让配置能回写成 JSON（读回来的是那个宽容解析器、写出去的是标准形状）。**

### `SegmentStatsCollector` 出现在注释里

**两个 `from_stats` 的注释都写「from a `SegmentStatsCollector`」**——**于是那份统计是由那个「段统计收集器」造出来的。** **本页不展开它，只确认这条来源。**

### 三个 `pub` 字段与一个 `pub(crate)` 方法

`field`、`missing` 是 `pub`（外面能读能写）；`from_stats` 是 `pub(crate)`；`merge_fruits`/`finalize` 是 `pub`。**于是「构造中间结果」这件事被收在 crate 内、而「合并与最终化」对外。**

**两个入参加一个中间结果，是这组类型的全部。**

**`finalize` 的 `&self` 说明它不是消耗型的。**

**两个 `pub` 入参、一个私有中间字段。**

**三条聚合、一份统计、五个字段。**

**再加一句：这些类型的体积都很小**——**两个字段的配置、一个字段的中间结果。**
## 怎么实现的

### `finalize` 的返回类型是 `Option<f64>`、而 `count` 那条也是

**`IntermediateCount::finalize` 返回 `Some(... as f64)`**——**永远 `Some`。** **而 `IntermediateMin::finalize` 返回 `self.stats.finalize().min`**——**那个可能是 `None`。**

**于是「计数」这个聚合在语义上永远不会给 `None`**，而「取最小」在空集合时给 `None`。**两条聚合的返回类型相同、但空集合时的行为不同。**

**这条差别藏在 `Option` 里、调用方要看自己的聚合是哪一条。**

### `deserialize_option_f64` 是一个「宽容」的反序列化器

**名字里的 `option` 与 `f64` 已经说明它做什么**——**把「可选的浮点」从多种 JSON 写法读进来。**

**注释里只给了字符串 `"10.0"` 这一个例子**——**于是「数字也能读」这件事是从「它是 `Option<f64>`」推出来的，不是注释说清的。**

**这条「宽容解析」与「严格序列化」并存**——**输出的 JSON 是一个数字、而输入可以是字符串。**


`MinAggregation` 的 `from_field_name` 与 `CountAggregation` 的同名方法逐行相同——**只差被构的类型。**

`finalize` 在两条里各被调用一次——**一次取 `count`、一次取 `min`。**

`merge_fruits` 的签名收 `other` 按值——**于是合并后对方的中间结果被消耗。**
## 一次操作里数据怎么变

配一条 `{"min": {"field": "score"}}`：反序列化时 `missing` 缺省为 `None` → `MinAggregation { field: "score", missing: None }`。

每个段各扫命中、累进各自的 `IntermediateStats`：`count` 加一、`sum` 加上值、`min` 在「还没值」或「新值更小」时更新、`max` 同理、`avg` 暂记。

各段的 `IntermediateMin` 被 `merge_fruits` 合起来：**`self.stats.merge_fruits(other.stats)` 把对方的统计并进来**——**于是五字段各自按自己的规则合**（计数相加、和相加、最小取更小的、最大取更大的）。

最后 `finalize()` 取 `min`——**若任何段都没有值、那个 `min` 是 `None`。**

配 `{"value_count": {"field": "score", "missing": "10.0"}}`：`missing` 被读成 `Some(10.0)`——**于是「这个文档没有 `score`」会按 10.0 参与计数。** **这条策略的效果是「计数也把缺值算进去」。**

再看 `GarbageCollectionResult`：一轮 GC 删掉 3 个文件、2 个删不掉 → `deleted_files` 三个、`failed_to_delete_files` 两个。**下一轮会再试那两个。**


第六条是「配了 `missing` 为 `null`」：`deserialize_option_f64` 读成 `None`——**与「不写」等价。**

第七条是「配了 `missing` 为数字」：读成 `Some(那个数)`——**于是缺值按它参与。**

第八条是「同一份配置序列化再读回」：`missing` 被写成数字（不是字符串）——**于是「输入宽、输出窄」。**

第九条是「三条聚合一起配、只扫一遍」」：**它们读同一份统计、于是「一次扫描出多个指标」在结构上是天然的。**

第十条是「某段一个命中都没有」：那份统计 `count` 为 0、三 个 `Option` 为 `None`——**于是 `min` 的 `finalize` 给 `None`。**

第十一条是「只配 `min`、值全在」：`min` 得 `Some(数)`——**与计数的 `Some` 同形、但来源不同。**

第十二条是「同一份统计被三条聚合各取一次」：**三次 `finalize` 都读它、都不改它**（`finalize` 是 `&self`）。

第十三条是「`merge_fruits` 收自己」：`self.stats.merge_fruits(self.stats)` 需要先克隆——**那条合并规则对同一份数据会不会重复累加，取决于它怎么写的。**

第十四条是「段数与最终结果的关系」：**每段各出一份中间结果、合并后得到一份**——于是最终值与段数无关（除求平均）。

第十五条是「`MaxAggregation` 与 `MinAggregation` 的关系」：**本页只读了两条（计数与最小），最大那条同形**——**于是「三条聚合共用一份统计」这条结论对最大也成立。**

第十六条是「配了 `missing` 但字段里全是值」：**那个策略没被用到**——**它的存在不影响结果。**
## 关键取舍

- **中间结果只包一层。** 三条聚合不需要各自的累加器；代价是「中间结果」这层名字有点空。
- **三个 `Option` 表示可能无值。** 空集合与「值为 0」分开；代价是调用方要处理 `None`。
- **`avg` 也是 `Option`。** 避免除零；代价是它不能直接由 `sum / count` 推出。
- **`missing` 用宽容的反序列化器。** 接受字符串；代价是「输入比输出宽」。
- **`missing` 默认 `None`。** 缺值忽略；代价是「缺值当某个数」必须显式开。
- **`from_stats` 是 `pub(crate)`。** 外面只能由框架包；代价是测试与外部调用受限。
- **`failed_to_delete_files` 不算失败。** 下一轮再试；代价是「删除没成功」这件事没有出现在错误通道里。
- **两把锁一阻塞一非阻塞。** 各对一种用途；代价是「以为写锁会等」这种误读。


八条取舍的共同背景是**这是一层「把统计量投成一张 JSON」的薄壳**：真正的累加在 `IntermediateStats` 里。

另有一条：**两条聚合都派生了 `PartialEq`，而中间结果也派生了**——**于是「两份中间结果是否相等」也能直接判**（用于测试）。
## 边界与常见误解

- **`min` 在空集合时给 `None`、`count` 总是 `Some`。** 两条聚合不同。
- **`missing` 默认忽略缺值。** 不是「当零」。
- **`missing` 接受字符串形式的数。** 输入比输出宽。
- **`avg` 是一个 `Option`、不是 `sum / count`。** 除零要单独处理。
- **`failed_to_delete_files` 不是错误。** 下一轮 GC 会重试。
- **`WritePtr` 是别名、不是结构。** 三层类型叠起来的一个名字。
- **两把锁语义在别的页里。** 本页只列字段与实例。

- **`null` 与「不写」等价。** 都是 `None`。
- **序列化写数字、反序列化收字符串。** 输入宽输出窄。
- **一次扫描可出多个指标。** 同一份统计。
- **空段给 `None`。** `count` 零、三个 `Option` 空。
- **`finalize` 是只读的。** `&self`、不改那份统计。
- **`min` 与 `count` 的 `Some` 来源不同。** 一个取自统计字段、一个总是构造的。
- **中间结果的份数等于段数。** 合并后只一份。
- **最终值通常与段数无关。** 平均那一项要注意权重。
- **本页只读计数与最小两条。** 最大同形。
- **`missing` 配了也可能没被用到。** 取决于有没有缺值。
- **体积都很小。** 两字段配置加一字段中间结果。
- **`MaxAggregation` 同形。** 本页未读它。
- **两个类型的体积都只有几十字节。** 一个串加一个可选的浮点。
- **`field` 是 `String`、不是引用。** 配置拥有那个名字。
- **这两条聚合的配置字段都是 `String`。** 拥有那个字段名。
- **本页未展开那份统计的累加细节。** 只讲投影关系。
- **`field` 与 `missing` 都是公开字段。** 可直接改。
- **中间结果那份统计是私有的。** 外面只能经 `finalize` 看。
## 源码落点

- [`CountAggregation` 的两个字段与两条注解](/D:/opensource-repos/search/tantivy/src/aggregation/metric/count.rs#L19-L31)：`field`、`missing`、`#[serde(default, deserialize_with = "deserialize_option_f64")]`、那段 JSON 例子。
- [`IntermediateCount` 的三处转发](/D:/opensource-repos/search/tantivy/src/aggregation/metric/count.rs#L41-L60)：`stats: IntermediateStats`、`from_stats` 的 `pub(crate)`、`merge_fruits`、`Some(self.stats.finalize().count as f64)`。
- [`MinAggregation` 的同形](/D:/opensource-repos/search/tantivy/src/aggregation/metric/min.rs#L19-L32)：与 count 逐字相同的两个字段。
- [`IntermediateMin::finalize` 取 `min`](/D:/opensource-repos/search/tantivy/src/aggregation/metric/min.rs#L50-L63)：`self.stats.finalize().min`。
- [`IntermediateStats` 的五个字段](/D:/opensource-repos/search/tantivy/src/aggregation/metric/stats.rs#L56-L67)：`count: u64`、`sum: f64`、`min`/`max`/`avg` 三个 `Option<f64>`。
- [`GarbageCollectionResult` 的两个列表](/D:/opensource-repos/search/tantivy/src/directory/mod.rs#L31-L46)：`deleted_files` 与 `failed_to_delete_files`，以及「Windows 上删 mmap 文件禁止」那段注释。
- [`WritePtr` 的三层别名](/D:/opensource-repos/search/tantivy/src/directory/mod.rs#L56-L60)：`BufWriter<Box<dyn TerminatingWrite + Send + Sync>>`。
- [`Lock` 的两字段与两把锁](/D:/opensource-repos/search/tantivy/src/directory/directory_lock.rs#L17-L45)：`filepath`、`is_blocking`、`INDEX_WRITER_LOCK` 的 `false` 与 `META_LOCK` 的 `true`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/aggregation/metric/count.rs`、`min.rs`、`stats.rs` 与 `src/directory/mod.rs`、`directory_lock.rs`，本页所有符号的出处。
- [Serde 的 `deserialize_with` 文档](https://serde.rs/field-attrs.html)：本页只用它确认「`deserialize_with` 可为一个字段指定自定义反序列化函数」这条语义。

## 与主核 / AI 的关系

这是「三条聚合共用一份统计」的形态：入参同形、中间结果只包一层、最终化各取一个字段。需要记住的三条边界是——`min` 在空集合时给 `None` 而 `count` 总是 `Some`、`missing` 默认是「忽略缺值」而不是「当零」、以及 `avg` 是 `Option` 而不是 `sum / count`。把第一条当成「都是数字」，会在空段上把 `None` 当 0 来用，得到一个「最小值为零」的假答案。
