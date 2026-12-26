---
project: tantivy
feature: sum-none-if-no-match
title: "SumAggregation::none_if_no_match（Option<bool>，Tantivy 非 Elasticsearch 扩展）：默认（None 或 Some(false)）空组序列化为 value 0；Some(true) 时返回 null。判在 intermediate_agg_result.rs 的 into_final_metric_result：先 IntermediateSum::finalize() 给 Option<f64>（count == 0 为 None），再看标志决定是否 unwrap_or(0.0)"
page_type: feature
schema_version: 2
refs:
  - path: src/aggregation/metric/sum.rs
    symbols: [Debug, Deserialize, Serialize, SumAggregation, field, missing, deserialize_option_f64, none_if_no_match, from_field_name, field_name, IntermediateSum, IntermediateStats, from_stats, merge_fruits, finalize, sum, count, tests, test_sum_finalize_returns_none_when_no_values, test_sum_finalize_returns_value_when_has_values, test_sum_merge_two_empty_still_none]
  - path: src/aggregation/intermediate_agg_result.rs
    symbols: [IntermediateSum, none_if_no_match, SumAggregation, as_sum, into_final_metric_result, finalize, IntermediateMetricResult, MetricResult, Sum, IntermediateMetricResult, req, value, unwrap_or]
---

# SumAggregation::none_if_no_match（Option<bool>，Tantivy 非 Elasticsearch 扩展）：默认（None 或 Some(false)）空组序列化为 value 0；Some(true) 时返回 null。判在 intermediate_agg_result.rs 的 into_final_metric_result：先 IntermediateSum::finalize() 给 Option<f64>（count == 0 为 None），再看标志决定是否 unwrap_or(0.0)

## 先讲个场景

一个 `sum` 聚合扫下来**没有任何值**（全部文档缺该字段）。 **这时输出 `0` 还是 `null`？** Elasticsearch 的传统是 `0`；**SQL 风格的调用方则希望 `null`**。 **Tantivy 给了个开关：`none_if_no_match`。** **这一页看它在哪判、默认是什么。**


一个 `sum` 聚合扫下来没有任何值（全部文档缺该字段）。

**这时输出 `0` 还是 `null`？**

**Elasticsearch 的传统是 `0`；SQL 风格的调用方则希望 `null`。**

**Tantivy 给了个开关：`none_if_no_match`。**

**这一页看它在哪判、默认是什么。**

**这个开关只在 `SumAggregation` 上有**——**于是**「其他聚合没有」。

**于是**「`min`/`max`/`avg` 空组本来就给 null」。

**再看「它为什么是 `Option<bool>` 而不是 `bool`」**——**于是**三态。

**于是**「`None` 让 serde 的 `skip_serializing_if` 生效」。

**再看「它只加在 `SumAggregation` 上」**——**于是**其他四个构造器没这个字段。

**再看「它说『matching the behavior of min, max, and avg』」**——**于是**「这几个空时本来就给 null」。

**于是**「只有 sum 需要 flag」。

**再看「它引用 cargo feature」**——**于是**本页没读 Cargo 特性。

**再看「`None` 那个字段对调用方是什么」**——**于是**「省略或写 `false` 都行」。

**再看「它是不是 public 字段」**——**于是** `pub none_if_no_match`。

**于是**「外部能设」。
## 一句话职责

`SumAggregation` 有一个追加字段 **`none_if_no_match: Option<bool>`**（带 `#[serde(default, skip_serializing_if = "Option::is_none")]`）。 **默认（`None` 或 `Some(false)`）空组输出 `value: 0`；`Some(true)` 时空组输出 `null`**。 **中间态 `IntermediateSum::finalize()` 返回 `Option<f64>`：`count == 0` 时返回 `None`**。 **决定「0 还是 null」的位置在 `intermediate_agg_result.rs` 的 `into_final_metric_result`**，它读 `req.agg.as_sum().and_then(|sum| sum.none_if_no_match).unwrap_or(false)`。

## 机制是什么

### 请求类上的那个字段

```
pub struct SumAggregation {
    pub field: String,
    #[serde(default, deserialize_with = "deserialize_option_f64")]
    pub missing: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub none_if_no_match: Option<bool>,
}
```

**`SumAggregation` 与 `Average`、`Min`、`Max`、`Count` 一样有 `field` 与 `missing`**；**但只有它多了 `none_if_no_match`**。 **注释原文**：**「非 Elasticsearch 扩展。`Some(true)` 时，若没收集到任何值（所有文档该字段为 missing/NULL），序列化结果返回 `"value": null`，与 `min`、`max`、`avg` 一致。`None` 或 `Some(false)`（默认）时返回 `"value": 0`，与 Elasticsearch 一致。给 SQL 风格的调用方：零行的 `SUM` 是 `NULL`、且要与「真加起来是 0」的桶区分。」**

### 构造函数

```
pub fn from_field_name(field_name: String) -> Self {
    Self { field: field_name, missing: None, none_if_no_match: None }
}
```

**`none_if_no_match: None`**——**于是**「默认走 Elasticsearch 那一套」。 **于是**「不传这个字段就是 `None`」。 **于是**「`#[serde(default)]` 也让省略时得 `None`」。 **于是**「`skip_serializing_if` 让它不被序列化」。 **于是**「默认的请求 JSON 与旧版一样」。

### 中间态

```
pub struct IntermediateSum { stats: IntermediateStats }
impl IntermediateSum {
    pub fn finalize(&self) -> Option<f64> {
        let stats = self.stats.finalize();
        if stats.count == 0 { None } else { Some(stats.sum) }
    }
}
```

**`finalize` 返回 `Option<f64>`**——**于是**「空组是 `None`」。 **注释说**：**「当没有收集到值时返回 `None`，与 `IntermediateMin`、`IntermediateMax`、`IntermediateAvg` 的 Rust 侧行为一致。Elasticsearch 与 SQL 的取舍在边界 `into_final_metric_result` 里做」**。 **于是**「中间层统一给 Option、出口层看 flag」。

### 出口层

```
IntermediateMetricResult::Sum(intermediate_sum) => {
    let none_if_no_match = req.agg.as_sum().and_then(|sum| sum.none_if_no_match).unwrap_or(false);
    let value = intermediate_sum.finalize();
    if none_if_no_match {
        MetricResult::Sum(value.into())
    } else {
        let value = Some(value.unwrap_or(0.0));
        MetricResult::Sum(value.into())
    }
}
```

**读 `req.agg.as_sum()` → `none_if_no_match` → `unwrap_or(false)`**——**于是**「标志的默认是假」。 **`value = intermediate_sum.finalize()`**——**于是**得到一个 `Option<f64>`。 **`if none_if_no_match`** → **原样 `value.into()`（`None` 就是空值）**；**否则 `Some(value.unwrap_or(0.0))`**。 **于是**「默认把 `None` 变 `0`」。

<figure class="wiki-viz" data-viz="tantivy-f49-sum-none-if-no-match" data-kind="flow-chart" data-title="sum 的空值：默认 0、可选 null"></figure>

## 数据结构长什么样

### 三个相关类型

| 类型 | 变量/字段 | 类型 |
|---|---|---|
| `SumAggregation` | `none_if_no_match` | `Option<bool>` |
| `IntermediateSum` | `stats` | `IntermediateStats` |
| `IntermediateSum::finalize` 返回 | — | `Option<f64>` |

**于是**「请求里是 `Option<bool>`、中间态是 `Option<f64>`、出口是 `MetricResult::Sum`」。 **于是**「三层」。

### `#[serde(...)]` 两条

**`#[serde(default)]`**：**省略 → `None`**。 **`skip_serializing_if = "Option::is_none"`**：**`None` 不写出去**。 **于是**「默认请求与旧版兼容」。 **于是**「只要 `Some(true)` 时才在 JSON 里出现」。

### `from_field_name`

**`Self { field: field_name, missing: None, none_if_no_match: None }`**——**于是**「构造器也把 flag 置 `None`」。 **于是**「用的是默认行为」。 **于是**「要 opt-in 得自己设 `Some(true)`」。


**读完这一节**：**三个类型、两条 serde 属性、一个构造器**——**于是**形状清楚。

**于是**「请求字段是 `Option<bool>`」。

**「中间态返 `Option<f64>`」**——**于是**三层都带 Option。

**再看「那张表的第三行」**——**于是**`IntermediateSum::finalize` 返回 `Option<f64>`。

**于是**「类型是 `Option<f64>`」。

**再看「最后一个 `Option<bool>` 的三种值」**——**于是** `None`、`Some(false)`、`Some(true)`。

**于是**「前两种走默认、第三种 opt-in」。

**再看「这段里那张表的列」**——**于是**「类型、变量、类型」三列。

**于是**「每个类型一样一行」。

**于是**「三层都点了」。

**再看「两条 serde」**——**于是** `default` 与 `skip_serializing_if`。

**于是**「一个读时、一个写时」。

**再看「`from_field_name` 那个构造器」**——**于是**它给 `field`、`missing: None`、`none_if_no_match: None`。

**于是**「默认就是 ES 兼容」。

**于是**「要 opt-in 就手动设」。

**于是**「把 `none_if_no_match` 设成 `Some(true)`」。

**再看「这个类为什么用 `Option<bool>`」**——**于是**它有三种状态。

**于是**「`None` 表示『没说』」。

**于是**「`Some(false)` 表示『明确说不要』」。

**于是**「`Some(true)` 表示『明确说要』」。

**于是**「前两种等价」。

**于是**「这就是为什么用 Option 而不是 bool」。

**再看「表下那两条 serde」**——**于是** `default` 让反序列化时缺省是 `None`。

**于是** `skip_serializing_if` 让序列化时不写 `None`。

**于是**「默认情况下就省掉了这个字段」。

**于是**「输出出来的 JSON 也更短、更干净」。

**再看「`missing` 那个字段」**——**于是**它也是 `Option<f64>`、用 `deserialize_option_f64`。

**于是**「它定义缺失文档怎么算」。

**于是**「默认忽略、也可当有值」。

**于是**「与 `none_if_no_match` 是两个不同问题」。

**于是**「别混」。

**再看「三个类型各自和 flag 的关系」**——**于是** `SumAggregation` 有、`IntermediateSum` 没有、`MetricResult::Sum` 不带。

**于是**「flag 只在请求那一层」。

**于是**「中间态与最终结果里面都不记录这个开关」。

**再看「`IntermediateSum` 的字段 `stats`」**——**于是**它只有一个字段、类型 `IntermediateStats`。

**于是**「包着那份统计」。

**于是**「`finalize` 从这里取 `count` 与 `sum`」。

**于是**「其余三个字段本页不用」。

**再看「`SumAggregation` 的另两个字段」**——**于是** `field: String` 与 `missing: Option<f64>`。

**于是**「本页只关注第三个」。

**于是**「`field` 是字段名」。

**于是**「`missing` 是缺失值处理」。

**于是**「三个字段并列」。

**于是**「上面那张表里没有单列这两个字段」。

**再看「表里『中间态是 Option<f64>』」**——**于是**无论 flag 是什么，它都一样。

**于是**「它就是 ES 与 SQL 这两种方言共同的起点」。

**于是**「到了出口层才分岔成两条路、一条给 ES、一条给 SQL」。
## 怎么实现的

### 为什么中间层总返回 Option

**注释说**：**「与 `IntermediateMin`、`IntermediateMax`、`IntermediateAvg` 的 Rust 侧行为一致」**——**于是**`IntermediateSum::finalize` 给 `Option<f64>`。 **于是**「不管方言、先给 Option」。 **于是**「方言选择留给出口」。

### 为什么不把 flag 判在 `finalize` 里

**注释说**：**「Elasticsearch 与 SQL 的取舍在边界 `into_final_metric_result` 里做」**——**于是**`finalize` 不关心它。 **于是**「`IntermediateSum` 与 flag 解耦」。 **于是**「合并与最终化不受 flag 影响」。

### 为什么默认是 `false`

**注释说「By default match Elasticsearch」**——**于是**不传 flag 时输出 `0`。 **于是**「Elasticsearch 兼容优先」。 **于是**「SQL 用户要 `null` 得显式开启」。

### 为什么 `Some(true)` 时 `value.into()`

**`Option<f64>` → `Option<f64>`**（`.into()` 不改值）——**于是**「`None` 就序列化为空」。 **于是**「`Some(42.0)` 转换之后仍然还是 `42.0`」。 **于是**「只是不把 `None` 变 `0`」。

### 为什么 `unwrap_or(false)`

**`none_if_no_match` 是 `Option<bool>`**——**于是**`None` 当 `false`。 **于是**「它与显式写 `Some(false)` 走的是同一条路径」。 **于是**「两条都走默认」。

### 测试覆盖了什么

**`sum.rs` 里有测试**：**`test_sum_finalize_returns_none_when_no_values`**（默认 `IntermediateSum` 的 `finalize()` 是 `None`）；**`test_sum_finalize_returns_value_when_has_values`**（`count=3、sum=42.0` 时 `Some(42.0)`）；**`test_sum_merge_two_empty_still_none`**（两个空的合并仍 `None`）；**`test_sum_aggregation_empty_index_default_matches_es`**（空索引默认输出 `0.0`）；**`test_sum_aggregation_empty_index_none_if_no_match_opt_in`**（`"none_if_no_match": true` 时空索引输出 `null`）。 **于是**「测试两个出口」。 **于是**「本页没运行它们」。

### 本页不展开的

**`IntermediateStats::finalize` 与 `merge_fruits` 的细节**、**`MetricResult::Sum` 的定义**、**序列化那一层**——**本页只读这两处再加 `intermediate_agg_result.rs` 的一段**。


**再看「为什么 `into()` 不改值」**——**于是** `Option<f64>` 到 `Option<f64>`。

**于是**「`Some(42.0)` 转换之后仍然还是 `42.0`」。

**于是**「只是不把 `None` 变 `0`」。

**再看「`req.agg.as_sum()` 是什么」**——**于是**从聚合请求里取出 `Sum` 变体。

**于是**`Option<&SumAggregation>`。

**于是**`and_then(|sum| sum.none_if_no_match)` 得 `Option<bool>`。

**于是**`unwrap_or(false)` 得 `bool`。

**再看「`MetricResult::Sum(value.into())` 里的 `into`」**——**于是**它把 `Option<f64>` 转成「被包装的值」。

**于是**「最终结果里带 Option」。

**于是**「序列化时 Option 的 None 就是 null」。

**再看「`stats.count == 0` 那一句」**——**于是**只看 `count`、不看 `sum`。

**于是**「哪怕 `sum` 是 0.0，只要 `count > 0` 就给 `Some(0.0)`」。

**于是**「真加起来等于零的桶是 `Some(0.0)`、空桶是 `None`」。

**于是**「这正是这个开关的区分所在：空组陪 0 还是 null」。

**再看「`finalize` 里的 `stats.finalize()`」**——**于是**它返回 `IntermediateStats`。

**于是**「再取 `count` 与 `sum`」。

**于是**「判断 count」。

**再看「`merge_fruits`」**——**于是** `self.stats.merge_fruits(other.stats)`。

**于是**「直接用统计的合并」。

**于是**「它完全不涉及 flag 的判定」。

**于是**「合并与出口这两件事被清晰地分开了」。

**再看「`deserialize_option_f64`」**——**于是** `missing` 用的反序列化器。

**于是**「本页没读它」。

**于是**「不展开」。

**再看「它怎么拿到 req」**——**于是** `into_final_metric_result` 收一个 `req`。

**于是**「从它里取 `agg`」。

**于是**「`as_sum()`」。

**再看「`unwrap_or(false)` 的类型」**——**于是** `Option<bool>` → `bool`。

**于是**「后续 `if` 里用」。

**再看「`as_sum()` 找不到就 `None`」**——**于是** `and_then` 之后仍 `None`。

**于是**「`unwrap_or(false)` 给 `false`」。

**于是**「这样得到一个安全的默认值」。

**再看「`value.into()` 与 `Some(value.unwrap_or(0.0)).into()`」**——**于是**两条分支都 `.into()`。

**于是**「两条分支的写法是对称的」。
## 一次操作里数据怎么变

**空索引、不传 flag**：**`SumAggregation` 的 `none_if_no_match = None`** → `into_final_metric_result` 里 `unwrap_or(false)` 得 `false` → `finalize()` 给 `None` → **`Some(None.unwrap_or(0.0)) = Some(0.0)`** → 序列化 `value: 0.0`。 **测试 `test_sum_aggregation_empty_index_default_matches_es` 断言这一点**。

**空索引、传 `true`**：**`none_if_no_match = Some(true)`** → `unwrap_or(false)` 得 `true` → `value.into()` = `None` → 序列化 `value: null`。 **测试 `test_sum_aggregation_empty_index_none_if_no_match_opt_in` 断言这一点**。

**有值**：**`count > 0`** → `finalize()` 给 `Some(stats.sum)` → 无论 flag 都给 `Some(sum)`。 **于是**「这个 flag 只影响空组、有值时不管」。

**合并两个空组**：**`merge_fruits` 后 `count` 仍 0** → `finalize()` 仍 `None`。 **于是**「空是稳定的」。


**下面按四种情形各走一遍。**

**先看空索引、不传 flag**：**`None` → `false` → `finalize()` 给 `None` → `unwrap_or(0.0)` → `Some(0.0)`**。

**再看空索引、传 `true`**：**`Some(true)` → `true` → `value.into()` → `None` → null**。

**再看有值**：**`count > 0`** → 无论 flag 都是 `Some(sum)`。

**最后合并两空组**：**仍 `None`**。

**再看「有值但 flag 为 `true`」**：**`count > 0` → `Some(stats.sum)`** → `value.into()` = `Some(sum)`。

**于是**「只要是有值的组、它就不会给你 null」。

**于是**「只有空组才看 flag」。

**再看「有值且 flag 为 `false`」**：**`Some(sum.unwrap_or(0.0))`**——**于是** `unwrap_or` 对 `Some` 不起作用。

**于是**「结果仍然是 `Some(sum)`、一点没变」。

**再看「四个情形的结果」**——**于是**「空+默认→0.0、空+true→null、有值→sum」。

**于是**「三行结论」。

**于是**「合并两空→仍 None」。

**再看「那三个测试的断言」**——**于是**第一个断言 `sum.finalize()` 是 `None`。

**于是**「默认的 `IntermediateSum` 空」。

**于是**「第二个测试断言 `Some(42.0)`」。

**于是**「有值时给 sum」。

**于是**「第三个断言两空合并仍 `None`」。

**再看「序列化的表现」**——**于是** `Some(0.0)` 写成 `"value": 0.0`。

**于是** `None` 写成 `"value": null`。

**于是**「两种结果在 JSON 里可辨」。

**再看「`Some(42.0)` 与 `Some(0.0)` 的区别」**——**于是** `Some(0.0)` 是「有值且和为零」。

**于是** `None` 是「没值」。

**于是**「两者 JSON 不同」。

**再看「如果有 `missing` 填充呢」**——**于是**按注释，缺失的文档可被当成某个值。

**于是**「那它们就不是『没值』」。

**于是**「`count` 不为零」。

**于是**「输出 sum 而不是看 flag」。

**再看「每条路径的输出」**——**于是**「空+default → 0.0；空+true → null；有值 → sum」。

**于是**「一共就是这样的三条路径了、没有别的」。

**于是**「flag 只影响第一条」。

**再看「同一个索引两次查询」**——**于是**同一个聚合、第一次带 flag、第二次不带。

**于是**「第一次空索引输出 null、第二次输出 0」。

**于是**「flag 是每次请求的」。

**于是**「不是全局设置」。

**再看「测试里那个 `IntermediateStats` 的构造」**——**于是** `count: 3, sum: 42.0, min: 10.0, max: 20.0, ..Default::default()`。

**于是**「其余字段用默认」。

**于是**「合它进来再 `finalize()` 得 `Some(42.0)`」。

**于是**「这是第二个测试的内容，它断言 `Some(42.0)`」。

**再看「测试名里的 `empty_index`」**——**于是**这两个测试都是空索引。

**于是**「一个不传 flag、一个传 `true`」。

**于是**「对照断言 0.0 与 null」。

**于是**「正好证明这个开关是生效的、两种结果都不一样」。
## 关键取舍

**再看「这个类在请求里怎么表现」**：**默认时请求 JSON 里根本没有这个字段（`skip_serializing_if`）。**

**于是**「对老客户端是向后兼容的」。

**于是**「加了这个开关之后、老的请求照样能被解析」。


**再补一句**：**两个计数（flag 与 `count`）都以「有没有值」为轴、但管的是两件事。**

**于是**「一个是输出格式怎么选、另一个是到底有没有值」。


- **默认 `0`。** 兼容 Elasticsearch；代价是「SQL 用户分不清空与零」。
- **加一个 `Option<bool>` 开关。** 可 opt-in；代价是「请求里有扩展字段」。
- **中间态永远是 `Option<f64>`。** 与 min/max/avg 一致；代价是「出口要再做一次转换」。
- **判断在出口。** 解耦；代价是「要看两处代码」。
- **`unwrap_or(false)`。** `None` 走默认；代价是「三步读」。
- **`skip_serializing_if = None`。** 默认请求不带字段；代价是「要显式 `Some(true)`」。
- **`from_field_name` 里置 `None`。** 构造默认；代价是「要单独设」。
- **`Some(true)` 时 `value.into()`。** 不改值；代价是「对 `None` 只是不 coercion」。
- **测试五种情形。** 覆盖多；代价是「本页没跑」。
- **不是 Elasticsearch 标准。** 它是 Tantivy 的扩展；代价是「别的实现不一定认识这个字段」。


**默认行为选 Elasticsearch 那一套**——**于是**兼容。

**代价是**「SQL 用户要显式开」。

**读 flag 用 `and_then` + `unwrap_or`**——**于是**一条链。

**把 flag 放请求而不是全局配置**——**于是**「逐个聚合选」。

**用 `count` 而不是 `sum` 判断空**——**于是**「能把空与真零分开」。

**代价是**「要多存一个 `count`」。

**用 `Option<bool>` 而不是 `bool`**——**于是**「保留『没说』这一态」。

**`merge_fruits` 不碰 flag**——**于是**「中间态只存纯数值、不记任何开关」。

**两个字段分开**——**于是**「一个管填、一个管输出」。

**从 `req` 拿 flag**——**于是**「不改中间态签名」。

**每次请求读 flag**——**于是**「灵活」。

**用 `and_then` 而不是 `expect`**——**于是**「匹配失败不 panic」。
## 边界与常见误解

- **默认（`None` 或 `Some(false)`）空组输出 `0`。** `test_sum_aggregation_empty_index_default_matches_es`。
- **`Some(true)` 时空组输出 `null`。** 这一点注释与测试都写着。
- **`IntermediateSum::finalize` 总是返回 `Option<f64>`。** 与 `none_if_no_match` 没有关系。
- **flag 只影响空组。** 有值时不变。
- **判断在 `into_final_metric_result`，不在 `finalize`。** 注释说。
- **字段有 `skip_serializing_if = "Option::is_none"`。** `None` 不写出去。
- **空索引与「全文档该字段 missing」都算没值。** 注释说「no values were collected（all documents had missing/NULL values）」。

- **请求字段是 `Option<bool>`。** 默认 `None`。
- **中间态返 `Option<f64>`。** 三层都带 Option。
- **空索引不传 flag 输出 0.0。** 默认行为。
- **有值不受 flag 影响。** 只影响空组。
- **`Some(false)` 与 `None` 同一路径。** 都走默认。
- **有值但 flag 为 `true`**——**于是**仍给 `Some(sum)`。
- **有值且 flag 为 `false`**——**于是** `unwrap_or` 不起作用。
- **两条 serde 一个读时、一个写时。** 要分清。
- **空+默认→0.0、空+true→null。** 核心结论。
- **有值→sum。** 无论是哪个标志。
- **`from_field_name` 把三个字段都设好。** 其中两个是 `None`。
- **要 opt-in 就把 `none_if_no_match` 设成 `Some(true)`。** 手动。
- **`IntermediateSum::default()` 的 `finalize()` 是 `None`。** 测试断言。
- **`Option<bool>` 有三种状态。** 前两种等价。
- **`None` 的 JSON 是 `"value": null`。** `Some(0.0)` 是 `"value": 0.0`。
- **`default` 缺省得 `None`。** 反序列化时。
- **`Some(0.0)` 与 `None` JSON 不同。** 一个是零、一个是空。
- **`missing` 与 `none_if_no_match` 是两个不同问题。** 一个是「缺失当什么值」、一个是「没值时输出什么」。
- **有 `missing` 填充时不算空组。** 因为 `count` 不为零。
- **flag 只在请求那一层。** 中间态与最终结果里都不记录这个开关。
- **flag 只影响「空+true」那条。** 其他两条不受影响。
- **`IntermediateSum` 只有一个字段 `stats`。** 包着统计。
- **flag 是每次请求的。** 不是全局设置。
## 源码落点

- [`SumAggregation` 的 `none_if_no_match` 字段与注释](/D:/opensource-repos/search/tantivy/src/aggregation/metric/sum.rs#L26-L39)：`#[serde(default, skip_serializing_if = "Option::is_none")] pub none_if_no_match: Option<bool>,`。
- [`from_field_name` 置 `None`](/D:/opensource-repos/search/tantivy/src/aggregation/metric/sum.rs#L43-L52)：`Self { field: field_name, missing: None, none_if_no_match: None }`。
- [`IntermediateSum::finalize` 与它的注释](/D:/opensource-repos/search/tantivy/src/aggregation/metric/sum.rs#L62-L90)：`if stats.count == 0 { None } else { Some(stats.sum) }`。
- [出口层 `into_final_metric_result` 的 `Sum` 分支](/D:/opensource-repos/search/tantivy/src/aggregation/intermediate_agg_result.rs#L500-L514)：`let none_if_no_match = req.agg.as_sum().and_then(|sum| sum.none_if_no_match).unwrap_or(false);`、`if none_if_no_match { … } else { let value = Some(value.unwrap_or(0.0)); … }`。
- [五个测试的名字](/D:/opensource-repos/search/tantivy/src/aggregation/metric/sum.rs#L92-L165)：`test_sum_finalize_returns_none_when_no_values`、`test_sum_finalize_returns_value_when_has_values`、`test_sum_merge_two_empty_still_none`、`test_sum_aggregation_empty_index_default_matches_es`、`test_sum_aggregation_empty_index_none_if_no_match_opt_in`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/aggregation/metric/sum.rs` 与 `src/aggregation/intermediate_agg_result.rs`，本页所有符号的出处。
- [Elasticsearch Sum aggregation 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/search-aggregations-metrics-sum-aggregation.html)：本页只用它说明「空组给 0」是 Elasticsearch 的传统行为（本页未实测）。

## 与主核 / AI 的关系

这一页是 Tantivy `sum` 聚合的空值出口开关 `none_if_no_match`：中间态 `finalize()` 总是 `Option<f64>`（`count == 0` 给 `None`），到 `into_final_metric_result` 才看 flag——默认把 `None` 变成 `0`（兼容 Elasticsearch），`Some(true)` 时保留 `None` 序列化为 `null`（给 SQL 风格调用方）。需要记住三条边界——默认是 0、flag 只影响空组、判断在出口层不在 `finalize`。
