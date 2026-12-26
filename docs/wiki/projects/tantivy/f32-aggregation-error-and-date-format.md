---
project: tantivy
feature: aggregation-error-and-date-format
title: "聚合的一整套报错：两种带一句话的内部/非法请求、一种从直方图解析错转换而来、两种带限与现值的超限（内存用字节数、桶数用整数）；以及一个把纳秒当 Unix 时间戳转成 RFC 3339 串的日期格式化函数"
page_type: feature
schema_version: 2
refs:
  - path: src/aggregation/error.rs
    symbols: [AggregationError, InternalError, InvalidRequest, DateHistogramParseError, MemoryExceeded, BucketLimitExceeded, ByteCount, Error, String, limit, current]
  - path: src/aggregation/date.rs
    symbols: [format_date, OffsetDateTime, Rfc3339, TantivyError, from_unix_timestamp_nanos, format, i64, i128]
---

# 聚合的一整套报错：两种带一句话的内部/非法请求、一种从直方图解析错转换而来、两种带限与现值的超限（内存用字节数、桶数用整数）；以及一个把纳秒当 Unix 时间戳转成 RFC 3339 串的日期格式化函数

## 先讲个场景

一次聚合请求进来、**可能出错**：**请求写错了、或者内存/桶数超过了限。** **于是要有「一类共同的聚合错误」。**

另一边：**聚合结果里按日期分桶、那个「键」是一串日子。** **内部的日期是一份整数（纳秒）**——**于是要把它转成一串人看得懂的 RFC 3339。**


第二层麻烦是**「日期怎么变成一串」**：内部那个数是纳秒，外面要 RFC 3339。

**两样各看一小段。**

**下面分两段。**

**一句结束：报错五样、日子一串。**


一次聚合请求可能出错，要么是请求本身不对，要么是资源超了限。


那三类分别是知道错了、资源超限、日期转换失败。


这两件事各自都有两层，本页把两层都讲一讲。


下面先看五种报错各自长什么，再看日期函数怎么走。


这两处的细节都不多，但每一处都有它自己的取舍。

**下面把这两处分开讲。**
## 一句话职责

`AggregationError` 是一个五个变体的枚举：`InternalError(String)`、`InvalidRequest(String)`、`DateHistogramParseError(#[from] DateHistogramParseError)`、`MemoryExceeded { limit: ByteCount, current: ByteCount }`、`BucketLimitExceeded { limit: u32, current: u32 }`。每个变体都带 `#[error("…")]` 的显示格式。`format_date(val: i64)` 把「自 Unix 纪元以来的纳秒」转成 RFC 3339 字符串（用 `time` 库）。

## 机制是什么

### 五个变体、五种「带什么」

```
pub enum AggregationError {
    InternalError(String),
    InvalidRequest(String),
    DateHistogramParseError(#[from] DateHistogramParseError),
    MemoryExceeded { limit: ByteCount, current: ByteCount },
    BucketLimitExceeded { limit: u32, current: u32 },
}
```

**两种带一句话的**（`InternalError` / `InvalidRequest`）——**一种是「另一个错误类型」被包进来**——**两种是「限与现值」的结构体变体。**

**那个 `#[from]`** 让 `DateHistogramParseError` 可以自动转成 `AggregationError`——**于是 `?` 能直接用。**

### 那个错误消息的格式

```
#[error("InternalError: {0:?}")]
#[error("InvalidRequest: {0:?}")]
#[error("Date histogram parse error: {0:?}")]
```

**前三者都是「前缀 + `{0:?}`」的格式**——**用调试打印。** **而两个超限的**：

```
#[error("Aborting aggregation because memory limit was exceeded. Limit: {limit:?}, Current: {current:?}")]
#[error("Aborting aggregation because bucket limit was exceeded. Limit: {limit:?}, Current: {current:?}")]
```

**「一句话说超过了什么、然后给限与现值」**——**而 `{limit:?}` 用的是调试打印（`Debug`），不是显示。**

**于是「限与现值」在消息里是 `{:?}` 打的**——**本页只按这个格式串说。**

### `MemoryExceeded` 的字段是 `ByteCount`

**`limit: ByteCount`、`current: ByteCount`**——**一个「字节数」单位的新类型（`common::ByteCount`）。** **于是「超过了多少字节」由这个类型说，不是裸整数。** **本页只按用到这个类型确认它是「字节数」。**

### `BucketLimitExceeded` 的字段是 `u32`

**两个都是 `u32`**——**于是「桶数」是一个无符号 32 位整数。** **于是「限与现值」在这里是「桶的个数」。**

**两条超限「结构一样、数值类型不同」**：**一个是 `ByteCount`、一个是 `u32`**——**于是不能用一个通用变体顶两个。** **而它们的消息格式几乎一样（只差 memory / bucket）。**

### 那个 `derive` 列表

**`#[derive(Debug, Clone, PartialEq, Eq, Error)]`**——**于是这个枚举能调试打印、能克隆、能比较相等、还能当 `Error`。** **而 `Error` 来自 `thiserror`（那种「用属性写显示格式」的库）。**

<figure class="wiki-viz" data-viz="tantivy-f32-aggregation-error-variants" data-kind="flow-chart" data-title="聚合的报错：五种各有各的字段"></figure>

<figure class="wiki-viz" data-viz="tantivy-f32-date-format-two-steps" data-kind="matrix-grid" data-title="一个纳秒数 → 一个时刻 → 一串 RFC 3339"></figure>

### `format_date`：纳秒 → RFC 3339

```
pub(crate) fn format_date(val: i64) -> crate::Result<String> {
    let datetime = OffsetDateTime::from_unix_timestamp_nanos(val as i128).map_err(|err| { TantivyError::InvalidArgument(format!("Could not convert {val:?} to OffsetDateTime, err {err:?}")) })?;
    let key_as_string = datetime.format(&Rfc3339).map_err(|_err| TantivyError::InvalidArgument("Could not serialize date".to_string()))?;
    Ok(key_as_string)
}
```

**两步、各带一个错误转换**：

1. **`from_unix_timestamp_nanos(val as i128)`**——**把那个 `i64` 扩成 `i128` 交给 `time` 库**。**失败**（比如越界）→ `TantivyError::InvalidArgument`，消息里带原值。
2. **`datetime.format(&Rfc3339)`**——**格式化成 RFC 3339 串**。**失败** → `TantivyError::InvalidArgument("Could not serialize date")`。

**「`val as i128`」那条**：**`from_unix_timestamp_nanos` 要的是 `i128`**——**而调用方给的是 `i64`**——**于是这里有一次扩宽。** **于是「范围」由那个函数决定。**

**「返回 `crate::Result<String>`」**——**于是错误是 crate 那个统一的 `TantivyError`、不是 `AggregationError`。** **这条是「这个函数属于聚合、但错误归到统一那个」。**


把这两层放在一起看，这一页的主题是**「聚合出错怎么报、日期怎么显示」**。

**那个 `derive` 里的 `Error` 是 `thiserror` 给的**——**于是 `#[error(...)]` 能用。**

**那个 `Error` 属性写的格式串里有 `{0:?}` 这种占位**——**于是显示时会填上那个串的调试形式。**

**那个 `time` 库的 `format` 要一个格式描述者**——**于是传 `&Rfc3339`。**

**那个 `format_date` 是 `pub(crate)`**——**于是它不是公开 API。**

**那个 `common::ByteCount` 是个新类型**——**于是它是字节数、不是普通整数。**

**那个 `Error` 属性在枚举上、变体上各一条**——**于是每个变体有自己一条消息。**

**那个 `Rfc3339` 是 `time` 库那个「格式描述者」**——**于是它单独成一个值。**

**那个 `Error` 宏的 `#[from]` 也生成了转换**——**于是不用手写 `impl From`。**

**那个 `format_date` 的名字里带 date**——**于是它是「日期那个」的格式化。**
## 数据结构长什么样

### 那个枚举放的是「显示用的字段」

**`InternalError` 与 `InvalidRequest` 各带一个 `String`**——**那串原样放进消息里（调试打印）。** **没有别的数据。**

### 两个超限的字段都在结构体里（命名）

**`MemoryExceeded { limit, current }` 与 `BucketLimitExceeded { limit, current }`**——**于是它们是带名字的字段。** **于是消息里的 `{limit:?}` 与 `{current:?}` 能直接取它们。**

### `ByteCount` 是什么

**来自 `common` 模块的一个类型**——**本页只说它是「字节数」。** **于是 `{:?}` 打出来的是什么格式、本页不展开。**

### `OffsetDateTime` 与 `Rfc3339`

**来自 `time` 库**——**`OffsetDateTime` 是一个「带时区的时刻」**、**`Rfc3339` 是那个格式描述。** **于是「一个纳秒数 → 一个时刻 → 一串」。**


### 那个枚举的五个变体分三类

**带一句话的（`InternalError`、`InvalidRequest`）、包另一个错误的（直方图解析错）、带两个数的（两个超限）。** **于是「看变体就知道该看什么」。**

### 那两条超限的「限与现值」

**`MemoryExceeded` 是两个 `ByteCount`、`BucketLimitExceeded` 是两个 `u32`。** **于是「限是什么单位」由字段类型说。**

### 一个 `String` 的变体

**`InternalError(String)` 与 `InvalidRequest(String)` 是元组变体**——**那个 `String` 就是消息。** **于是 `{0:?}` 能取到它。**

**一个枚举、两个 `String`、一个被包进来的错、两组数。**

**那两类带句的、那一类带错的。**

**一个枚举加一个带时区时刻。**

**枚举有五个、带时区时刻只一个。**

**枚举里三个变体一字段、两个两字段。**

**这与「三种情形各一种」一致。**

**那五种带的东西各不相同。**

**一枚枚举、两个 `ByteCount`、两个整数。**

**一个枚举、一个格式函数。**

**这个枚举里两个变体带一个字段、两个带两个、一个带别错。**

**那个别错是一个解析错误。**

**那五个变体各有各的字段。**

**那条 `Date histogram parse error` 的显示带 `Debug`。**


这节把五种变体各带什么写清楚，再讲那个日期函数的两步。


那个枚举一个类型里装五样，编号靠变体名。


两个超限各有一对字段，分别表示限值和当前值，这两种情形一眼就能看出差别在哪。


它的五个变体之间没有继承关系，全靠枚举名区分是哪一类，错误消息里也用枚举名开头。


下面逐条来看这些变体各自的字段，以及那个日期值是怎么变成一串的。


那个函数返回的只是一个字符串，没有别的结构，调用方拿它当桶的键就行。

**那些变体里没有嵌套数组。**
## 怎么实现的

### 为什么 `from_unix_timestamp_nanos` 收 `i128`

**`time` 库的那个函数签名要 `i128`**——**于是这里要扩宽。** **于是「一个 `i64` 数」在转之前时扩大了、但范围没变。**

### 那两个 `map_err`

**每步都可能失败、于是各带一个 `map_err`**——**把「那个时刻库的错误」变成 `TantivyError::InvalidArgument`。** **于是这个函数只返回一种错误、带两种情况（转换失败 / 序列化失败）。**

### 那个错误消息的「两数都在」

**「`Limit: {limit:?}, Current: {current:?}`」**——**于是看消息就能知道是「超过多少」。** **本页只按那个格式串说。**

### 本页不展开的

**`DateHistogramParseError` 的定义与它的显示格式**——**本页只按「它被包进来」说。** **也**没读 `DateHistogramParseError` 那个 `From` 之外怎么用。


**那个错误枚举里没有别的方法**——**于是它只是「数据 + 格式」。**

**那个 `format_date` 收一个 `i64`**——**于是「值的范围」是 `i64`。**

**那个第一步的 `map_err` 里用 `format!` 拼一句话**——**于是原值也在，方便看。**

**那个 `AggregationError` 没有 `impl Display` 手写**——**是那个 derive 给的。**

**那个 `AggregationError` 在 `aggregation` 模块里**——**于是与聚合请求放一起。**

**那个 `use common::ByteCount`**——**于是这个文件依赖那个模块。**

**那个 `AggregationError` 的 `Display` 由 `thiserror` 的宏生成**——**于是不用手写 `fmt`。**

**那个 `from_unix_timestamp_nanos` 的返回值是 `OffsetDateTime`**——**于是下一步能调 `format`。**
## 一次操作里数据怎么变

**一个内部错误**：`AggregationError::InternalError("…".to_string())` → `to_string()` 的显示是「InternalError: "…"」。

**一个直方图解析失败**：`let e: DateHistogramParseError = …; let agg: AggregationError = e.into();`——**走那个 `#[from]`。**

**内存超限**：`AggregationError::MemoryExceeded { limit, current }` → 显示「Aborting aggregation because memory limit was exceeded. Limit: …, Current: …」。

**`format_date(0)`**：`OffsetDateTime::from_unix_timestamp_nanos(0)` → 纪元那一刻 → `format(&Rfc3339)` → 像「1970-01-01T00:00:00Z」这样的串。**用一个越界的数** → 第一步 `map_err` → `InvalidArgument`。


**再看一个「日期直方图解析错」被转成聚合错**：**`from(e)` 或 `e.into()`**——**于是外面看到的是 `AggregationError::DateHistogramParseError(e)`。** **显示时带「Date histogram parse error:」前缀。**

**一个细节：`format_date` 那个错误是「无效参数」**——**于是它不在那个聚合错误里。**

**再看一个「桶数超限」**：`BucketLimitExceeded { limit, current }` 给两个数——显示时同样带那两个数。**

**一个细节是那个 `#[from]`**：**它让 `?` 能把 `DateHistogramParseError` 直接变聚合错**——**于是调用方不用手动包。**

**再看一个「非法请求」**：`InvalidRequest("...")` → 显示「InvalidRequest: "..."」——**于是「为什么非法」只在那个串里。**

**一个细节是那些显式 `to_string`**：**`format_date` 第二步用 `.to_string()` 给一句写死的串**——**于是不穿插别的字段。**

**再看一个「`format_date` 那第二步返回 `Ok`」**：**得到的是那个串**——**于是调用方能把它当键。**

**一个细节是那个 `OffsetDateTime` 值**——**它只在函数里**——**于是外面只看得到串。**

**再看一个「聚合错误被克隆」**：**`Clone` 让这个错误能再拷一份**——**于是能放进多个结果。**

**一个细节是 `PartialEq`/`Eq`**：**两个错误能比较**——**于是测试里能断言。**

**再看一个「`current` 大于 `limit` 的桶超限」**：**那两个数是构造时给的**——**于是「超了多少」由调用方填。**

**一个细节是那个 `limit` 与 `current` 都是必填字段**——**没有默认。**

**再看一个「`format_date` 第一步成功、第二步失败」**：**返回「Could not serialize date」**——**于是调用方知道是哪一步。**

**一个细节是那两步的先后**：**先转换、再格式化**——**于是错了能分出是哪一步。**

**再看一个「内部错误里的字符串带引号」**：**`{:?}` 会给它包引号**——**于是显示时有点冗余、但保持原样。**

**一个细节是那些消息是英文**——**于是外面读日志时是那一串。**

**再看一个「`format_date` 用负数」**：**一个负的纳秒数**——**是纪元之前**——**转出来的 RFC 3339 带负年之类。** **本页只按那个函数接受有符号整数说。**

**一个细节是那个 `format_date` 不处理时区**——**于是返回的是 UTC。**

**再看一个「错误经 `to_string()` 变一个串」**：**给的是显示形式**——**于是日志里那一句**。

**一个细节是那个 `AggregationError` 能当 `std::error::Error`**——**于是能进 `Box<dyn Error>`。**
## 关键取舍

- **一个枚举、五个变体。** 聚合的错误都走同一类型；代价是「两种带串、一种带别的错、两种带结构」各索各的。
- **内部/请求都用 `String`。** 自由文本；代价是没有结构化字段。
- **直方图解析错误用 `#[from]`。** `?` 能自动转；代价是「那一个变体只装外部类型」。
- **两种超限各一个变体。** 消息清晰；代价是两个格式串几乎一样、要维护两份。
- **内存用 `ByteCount`、桶数用 `u32`。** 单位明确；代价是两处的数值类型不一。
- **消息用 `{:?}` 打字段。** 调试式；代价是显示的形态是调试式。
- **`format_date` 返回 `TantivyError`。** 统一；代价是「聚合里也有别的错误类型」。
- **`i64 → i128` 扩宽。** 能交给库函数；代价是范围仍由 `i64` 定。


八条取舍的共同背景是**一个聚合的错误类型与一个日期格式化小函数**。

**那个枚举里没有「纯数字的码」**——**于是「哪类错」靠变体。**

**那个 `format_date` 不带时区参数**——**于是它输出 UTC。**
## 边界与常见误解

- **`MemoryExceeded` 的两个字段是 `ByteCount`、`BucketLimitExceeded` 的是 `u32`。** 两种数值类型。
- **消息里字段用 `{:?}` 打。** 调试格式。
- **`format_date` 返回的是 `TantivyError::InvalidArgument`。** 不是 `AggregationError`。
- **`format_date` 两步各可能失败。** 「转换失败」与「序列化失败」有各自的错。
- **`#[from]` 让直方图解析错自动转成聚合错。** `?` 直接用。
- **那个 `val as i128` 是扩宽。** `i64` → `i128`。

- **直方图解析错经 `From` 变聚合错。** 那一变体只装它。
- **`format_date` 的错是 `TantivyError::InvalidArgument`。** 不是聚合错。
- **`?` 能把直方图解析错变聚合错。** `#[from]`。
- **桶数超限的两个字段是 `u32`。** 不是字节数。
- **`InvalidRequest` 的原因只在那个串里。** 没有别的字段。
- **`format_date` 第二步的错是一句写死的话。** 不带原值。
- **`format_date` 只返回串。** 那个时刻值不外露。
- **第一步的错带原值。** 第二步不带。
- **聚合错误可克隆、可比较。** 那个 derive 给的。
- **那个枚举是 `pub enum`。** 外面能用。
- **超限的两个字段都必须填。** 没有默认。
- **`format_date` 是 `pub(crate)`。** 不是公开。
- **先转换、再格式化。** 两步错各有各的。
- **那个 `OffsetDateTime` 只在函数内。** 不外露。
- **`InternalError` 的串在显示里带引号。** 因为 `{:?}`。
- **消息是英文。** 按格式串。
- **`format_date` 收有符号数。** 负数表示纪元前。
- **它输出 UTC。** 不带时区参数。
- **错误能变一串。** 走显示。
- **能当标准错误。** 那个 derive 给的。
## 源码落点

- [`AggregationError` 的五个变体](/D:/opensource-repos/search/tantivy/src/aggregation/error.rs#L8-L16)：`InternalError(String)`、`InvalidRequest(String)`、`DateHistogramParseError(#[from] DateHistogramParseError)`、`MemoryExceeded { limit: ByteCount, current: ByteCount }`、`BucketLimitExceeded { limit: u32, current: u32 }`。
- [前三者的错误消息格式（`{0:?}`）](/D:/opensource-repos/search/tantivy/src/aggregation/error.rs#L11-L16)：`#[error("InternalError: {0:?}")]`、`#[error("InvalidRequest: {0:?}")]`、`#[error("Date histogram parse error: {0:?}")]`。
- [`MemoryExceeded` 的消息与两个 `ByteCount` 字段](/D:/opensource-repos/search/tantivy/src/aggregation/error.rs#L17-L28)：`Aborting aggregation because memory limit was exceeded. Limit: {limit:?}, Current: {current:?}`、`limit: ByteCount`、`current: ByteCount`。
- [`BucketLimitExceeded` 的消息与两个 `u32` 字段](/D:/opensource-repos/search/tantivy/src/aggregation/error.rs#L29-L37)：`bucket limit was exceeded`、`limit: u32`、`current: u32`。
- [`format_date` 的第一步：`i64 as i128` → `from_unix_timestamp_nanos`](/D:/opensource-repos/search/tantivy/src/aggregation/date.rs#L7-L13)：`OffsetDateTime::from_unix_timestamp_nanos(val as i128)`、`TantivyError::InvalidArgument(format!("Could not convert {val:?} to OffsetDateTime, err {err:?}"))`。
- [`format_date` 的第二步：格式化并映射错误](/D:/opensource-repos/search/tantivy/src/aggregation/date.rs#L14-L17)：`datetime.format(&Rfc3339)`、`InvalidArgument("Could not serialize date".to_string())`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/aggregation/error.rs` 与 `src/aggregation/date.rs`，本页所有符号的出处。
- [`OffsetDateTime::format` 文档](https://docs.rs/time/latest/time/struct.OffsetDateTime.html)：本页只用它确认「格式化成某个格式描述（`Rfc3339`）」这条语义。

## 与主核 / AI 的关系

这一页是一套聚合错误的形状（五种变体、各带不同字段、各有一条显示格式），外加一个「把纳秒转成 RFC 3339 串」的小函数。需要记住的三条边界是——两种超限的字段类型不同（`ByteCount` 与 `u32`）、`format_date` 的错误是 `TantivyError::InvalidArgument` 而不是聚合错误、以及那个 `val as i128` 是一次扩宽。把第一处当成同一种「整数」，会在拼消息或比较时遇到类型不匹配。
