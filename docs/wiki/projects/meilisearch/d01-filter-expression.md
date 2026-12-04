---
project: meilisearch
feature: filter-expression
title: 过滤表达式解析与位图求值
page_type: feature
schema_version: 1
refs:
  - path: crates/filter-parser/src/lib.rs
    symbols: [parse_filter, FilterCondition, Token, OwnedSpan]
  - path: crates/milli/src/search/facet/filter/mod.rs
    symbols: [Filter, MAX_FILTER_DEPTH]
  - path: crates/milli/src/search/facet/filter/index_filter.rs
    symbols: [IndexFilter, evaluate, serialize_index_filter_to_filter_string]
---
## 一句话职责

过滤字符串先被 nom 解析成一棵 `FilterCondition` 条件树（文本层），再翻成 `IndexFilter`（字段号层）并求值成文档位图。

## 机制是什么

过滤有两棵树，代表两个阶段：

- **文本树** `FilterCondition`：`Token` 保存的是原文片段（`OwnedSpan` 持有 `Arc<String>` 与原串里的 `Range<usize>`），字段名还没换成字段号；
- **字段号树** `IndexFilterCondition`：字段已解析成 `(FieldId, 后缀路径)`，值已归一化，可以拿去查 facet 库。

`filter-parser/src/lib.rs` 的模块注释就是完整文法：

```text
filter         = expression EOF
expression     = or
or             = and ("OR" WS+ and)*
and            = not ("AND" WS+ not)*
not            = ("NOT" WS+ not) | primary
primary        = (WS* "(" WS* expression WS* ")" WS*) | geoRadius | in | condition | exists | not_exists | to
```

`FilterCondition` 的变体与文法对得上：`Not(Box<Self>)`、`Condition{fid, op}`、`In{fid, els}`、`Or(Vec<Self>)`、`And(Vec<Self>)`，再加三个空间关系 `GeoLowerThan` / `GeoBoundingBox` / `GeoPolygon`、一个 `VectorExists`、一个 `Foreign`。

深度上限在**两层各有一份、数值不同**：

```rust
// crates/filter-parser/src/lib.rs
const MAX_FILTER_DEPTH: usize = 150;

// crates/milli/src/search/facet/filter/mod.rs
const MAX_FILTER_DEPTH: usize = 2000;
```

前者是**解析深度**（递归下降的括号层数），后者是**求值深度**（`token_at_depth` 与 `fids(MAX_FILTER_DEPTH)` 遍历的树深）。同名不同值不是笔误：解析器用小的上限挡住构造期的爆炸，求值侧用大的上限覆盖 AND 数组摊平后的宽度。

`Filter` 是字段号层之前的门面，除了 `from_str` 还有 `from_json` / `from_array`：

```rust
Value::Array(arr) => Self::parse_filter_array(arr)
```

数组语义是「外层 AND、内层 OR」——`parse_filter_array` 对每个元素：字符串当 AND 的一项，数组当 OR 的一组，最后由 `from_array` 组装，并在末尾检查深度：

```rust
if let Some(token) = and.token_at_depth(MAX_FILTER_DEPTH) {
    return Err(token.to_external_error(FilterError::TooDeep).into());
}
```

## 怎么实现的

解析器是 `nom` 的递归下降，`parse_primary` 里有一段注释解释了它为什么长这样：

```rust
// Made a random block of functions because we reached the maximum number of elements per alt
alt((parse_geo_radius, parse_geo_bounding_box, parse_geo_polygon)),
```

`nom::branch::alt` 的元组有元素数上限，只好把同类解析器再包一层 `alt` 嵌套。而 `parse_primary` 末尾两个解析器的顺序也有讲究：

```rust
// the next lines are only for error handling and are written at the end to have the less possible performance impact
parse_geo,
parse_geo_distance,
parse_geo_point,
parse_error_reserved_keyword,
```

——错误诊断用的解析器排在最后，正确路径不受它们拖累。`parse_geo_radius` / `parse_geo_bounding_box` / `parse_geo_polygon` 排在前面是因为它们成功时必须是「有效输入」。

`parse_filter` 本体只有一行语义：`terminated(|input| parse_expression(input, 0), eof)`——**必须吃完全部输入**，`eof` 让「`a = 1 b = 2`」这种漏写 AND 的输入直接报错，而不是静默只解析前半段。

求值侧 `IndexFilter::evaluate` 先做一次全局前置校验，再递归：

```rust
for fid in self.condition.fids(MAX_FILTER_DEPTH) {
    let attribute = fid.fragment();
    if matching_features(attribute, &filterable_attributes_rules).is_some_and(|(_, features)| features.is_filterable())
        || attribute == RESERVED_VECTORS_FIELD_NAME
        || attribute == SHARD_FIELD
    { continue; }
    Err(fid.to_external_error(FilterError::AttributeNotFilterable { ... }))?;
}
```

注释说「to avoid doing this for each recursive call we're going to do it ONCE ahead of time」——**可过滤性检查全部提前**，递归里不再校验。这既省成本，也让错误信息能一次性带出「可用模式清单」（`filtered_matching_patterns`）。

真正的求值在 `evaluate_operator`，它先把运算符翻成 `ValueBounds`：

```rust
pub enum ValueBounds {
    Range { normalized: (Bound<String>, Bound<String>), number: Option<(Bound<f64>, Bound<f64>)> },
    FieldIsEmpty, FieldIsNull, FieldExists,
    Equal { normalized: String, number: Option<f64> },
    NotEqual { normalized: String, number: Option<f64> },
    Contains { normalized: String }, StartsWith { normalized: String },
}
```

`Range` 同时带字符串界与数字界两份——因为同一个值既可能落在 `facet_id_string_docids` 也可能落在 `facet_id_f64_docids`，`number` 用 `Option` 表示「这段不是数字」。`ValueBounds::new` 对 `GreaterThan` 造 `(Excluded(number), Included(f64::MAX))` 与 `(Excluded(str), Unbounded)`，对 `Between` 造双侧闭区间，对 `Null` / `Empty` / `Exists` 直接落成三个专用变体。

运算符与字段能力的匹配也是先校验后执行：

```rust
Condition::GreaterThan(_) | ... | Condition::Between { .. } if !features.is_filterable_comparison() => {
    return Err(generate_filter_error(...));
}
```

每条 `if !features.is_filterable_xxx()` 对应一类运算符（comparison / empty / null / exists / equality），不匹配就返回带上下文的错误——**能力模型是细粒度的**，一个字段可以只允许相等过滤而不允许范围过滤。

`IndexFilter` 还实现了 `BitAnd` / `BitOr`，直接把 `a & b` 变成 `And(vec![a, b])` ——这让「查询里的 filter」与「动态搜索规则注入的 filter」可以纯符号地合并（`intersect_index_filters` / `union_index_filters`）。`serialize_index_filter_to_filter_string` 则反向把字段号树写回文本，用于把规则回显或转发给远端。

## 关键取舍

**源码事实：** `filter-parser/src/lib.rs` 的 `const MAX_FILTER_DEPTH: usize = 150` 与 `milli/src/search/facet/filter/mod.rs` 的 `const MAX_FILTER_DEPTH: usize = 2000` 同名不同值；`parse_filter` 是 `terminated(|input| parse_expression(input, 0), eof)`；`parse_primary` 注释写着「Made a random block of functions because we reached the maximum number of elements per alt」与「the next lines are only for error handling」；`IndexFilter::evaluate` 用 `fids(MAX_FILTER_DEPTH)` 一次性前置校验可过滤性并注释「ONCE ahead of time」；`ValueBounds` 的 `Range` 同带 `Bound<String>` 与 `Option<(Bound<f64>, Bound<f64>)>`。

**架构推论：** 两棵树（文本树 → 字段号树）让「语法正确」与「语义可用」分成两次报错：语法错带 `Span` 与行列，语义错带「可用字段模式」。代价是字段名替换与归一化集中在转换那一步，那一步的正确性决定所有运算符的行为。

**架构推论：** 深度上限分两处、数值不同，是把「构造期」与「求值期」的风险分开建模；代价是同名常量分布在两个 crate，改一个忘一个就会出现「能解析但不能求值」或反之。

**架构推论：** `eof` 强制吃完输入，把「漏写运算符」从静默半解析变成明确错误；代价是所有合法的宽松写法（例如尾随空白之外的东西）都不被接受。

**而有一处主核明显更强：** 主核 `engine/db/` 的过滤是 SQL 谓词，由查询层编译成算子并带有代价估计与 `EXPLAIN` 输出，`where` 子句的执行计划可读；这里的过滤只有「求出一个位图」这一条路径，任何字段无论选择率高低都按同一套 `explore_facet_levels` 走，没有基于基数或直方图的路径选择，也没有可导出的计划。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/filter-parser/src/lib.rs` | `parse_filter` | 完整入口，强制吃到 EOF |
| `crates/filter-parser/src/lib.rs` | `FilterCondition` | 文本层条件树（含 geo/vector/foreign） |
| `crates/filter-parser/src/lib.rs` | `Token` | 片段 + 原始串引用 + 位置 |
| `crates/filter-parser/src/lib.rs` | `OwnedSpan` | 以 `Arc<String>` 与区间持有原文 |
| `crates/milli/src/search/facet/filter/mod.rs` | `Filter` | 字段号层之前的门面，支持字符串与 JSON 数组 |
| `crates/milli/src/search/facet/filter/mod.rs` | `MAX_FILTER_DEPTH` | 求值侧深度上限 2000 |
| `crates/milli/src/search/facet/filter/index_filter.rs` | `IndexFilter` | 字段号层条件树与位图求值 |
| `crates/milli/src/search/facet/filter/index_filter.rs` | `evaluate` | 前置校验可过滤性后递归求值 |
| `crates/milli/src/search/facet/filter/index_filter.rs` | `serialize_index_filter_to_filter_string` | 把字段号树写回过滤文本 |
| `crates/milli/src/search/facet/filter/value_bounds.rs` | `ValueBounds` | 运算符到字符串/数字双界区间的映射 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：过滤器语法](https://www.meilisearch.com/docs/learn/filtering_and_sorting/filter_expression_reference)
- [nom：Rust 解析器组合子库](https://github.com/rust-bakery/nom)
- [RoaringBitmap 论文与实现](https://roaringbitmap.org/)

## 与主核 / AI 的关系

过滤在两边都是「把条件变成文档集」，区别在条件的表达能力与计划能力。

**「两棵树」对应主核的解析与规划两阶段。** 主核把 SQL 文本解析成语法树再规划成算子树，字段解析、类型检查、代价估计都在规划期；meilisearch 的文本树到字段号树只是「语法到语义」的翻译，没有任何计划选择。

**「可过滤性前置校验」对应主核的权限与类型校验。** 主核在规划期就拒绝无权限的列与类型不匹配的谓词；meilisearch 用 `matching_features(...).is_some_and(|(_, features)| features.is_filterable())` 在递归前一次性校验，并把可用模式回给用户。

**「`ValueBounds` 双界」对应主核索引的多种访问路径。** 主核的 B 树索引能按区间扫，数值列与字符串列各走各的算子；meilisearch 用同一个 `Range` 变体同时携带两种界，由底层决定查哪个库。

**「`eof` 强制吃完」对应主核解析器的语句结束检查。** 主核要求完整语句，多余 token 直接报语法错；meilisearch 用 `terminated(..., eof)` 达到同样效果。

对 agent 工程最直接的五条启示：其一，**语法错误与语义错误要分两次报，各自带足够的定位信息**；其二，**深度上限要明确它挡的是哪一阶段**，两处同名常量必须交叉引用说明；其三，**把能力校验提前出递归**，既省成本也让错误信息完整；其四，**解析必须强制消费到输入结束**，半解析是静默错误的最大来源；其五，**诊断用的解析分支排在最后**，别让错误处理拖慢正常路径。
