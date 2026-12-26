---
project: quickwit
feature: query-dsl-string-or-struct-and-not-nan-boost
title: "查询 DSL 的两处「值可以是两种东西」：一个查询写成字符串或对象都行、走手写访问者而不是匿名并集；以及带 boost 的浮点用一个类型挡掉 NaN"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-query/src/elastic_query_dsl/string_or_struct.rs
    symbols: [StringOrStructForSerialization, string_or_struct, StringOrStructVisitor, Visitor, PhantomData, deserialize_any, visit_i64, visit_u64, visit_str, visit_map, MapAccessDeserializer, expecting, deserialize]
  - path: quickwit/quickwit-query/src/not_nan_f32.rs
    symbols: [NotNaNf32, ZERO, ONE, TryFrom, From, is_nan, Eq]
  - path: quickwit/quickwit-query/src/lib.rs
    symbols: [BooleanOperand, MatchAllOrNone, And, Or, MatchNone]
  - path: quickwit/quickwit-query/src/elastic_query_dsl/visitor.rs
    symbols: [QueryDslVisitor, visit, visit_query_string, visit_bool_query, visit_term, visit_match_all, visit_match_none, visit_range]
---

# 查询 DSL 的两处「值可以是两种东西」：一个查询写成字符串或对象都行、走手写访问者而不是匿名并集；以及带 boost 的浮点用一个类型挡掉 NaN

## 先讲个场景

一个字段查询可以写成**纯字符串**（`{"field": "my query"}`），也可以写成一个**对象**（`{"field": {"query": "my query", "default_operator": "OR"}}`）。

struct 要接受这两种写法。`serde` 的 `untagged` 枚举本可以做到——但那个文件里有一句注释说明了为什么不：**「in order to keep good errors」**。

另一处是**带权重的浮点**：`boost` 这个值若是 `NaN`，后面所有比较都不成立。于是用一个包装类型在反序列化时就把它挡住。


第二层麻烦在**「`NaN` 会让比较全错」**：`boost` 若是 `NaN`，后面那串大小比较没有一条成立——**排序、过滤都可能静默出错**。

以及一个查询对象有两种写法的**出处**：这份 DSL 与 ES/OpenSearch 部分兼容，那种「简写与全写」是 ES 里就有的。

一个查询写两种形状、一个浮点有两种「合法与非法」——**两处的做法都是「用类型把它固定下来」**。

一个查询的两种写法来自 ES 的约定，NaN 这一条来自「比较要求全序」。

一个「兼容 ES 查询语法」的库，**这两处都是它选择宽容（两种写法都收）与选择严格（挡住 NaN）的例子**。

一个字段查询的两种写法在 ES 参考文档里各有一段；这个库把两段合并到同一个类型的解里。
## 一句话职责

`StringOrStructForSerialization<T>` 是一个 `#[serde(transparent)]` 的壳，里面那个字段走 `deserialize_with = "string_or_struct"`。`string_or_struct` 调 `deserialize_any` 带一个手写访问者 `StringOrStructVisitor<T>`：`visit_str` 造一个 `T`、`visit_map` 交给 `T` 自己的解、`visit_i64`/`visit_u64` 先转成串再走 `visit_str`。`NotNaNf32(f32)` 用 `TryFrom<f32>` 在 `is_nan()` 时返回错误。

## 机制是什么

### 一个壳类型 + 一个访问者

```
#[derive(Deserialize)]
#[serde(transparent)]
pub(crate) struct StringOrStructForSerialization<T>
where T: From<String>, for<'de2> T: Deserialize<'de2>,
{
    #[serde(deserialize_with = "string_or_struct")]
    pub inner: T,
}
```

**`transparent` 说明这层壳不改变 JSON 的形状**——它就是那个 `T`。**而 `deserialize_with` 把那个字段的解析换成手写的函数**。

**那条 `for<'de2> T: Deserialize<'de2>` 是高阶生命周期约束**——意思是「`T` 对**任何**生命周期都能反序列化」。**这条不能写成 `T: Deserialize<'de>`**——因为那个 `'de` 是外层函数的、而 `T` 的解要用在访问者内部。

### 访问者的四支

```
fn visit_str<E>(self, query: &str) -> Result<T, E> { Ok(T::from(query.to_string())) }
fn visit_map<M>(self, map: M) -> Result<T, M::Error> {
    Deserialize::deserialize(de::value::MapAccessDeserializer::new(map))
}
fn visit_i64<E>(self, v: i64) -> Result<T, E> { self.visit_str(&v.to_string()) }
fn visit_u64<E>(self, v: u64) -> Result<T, E> { self.visit_str(&v.to_string()) }
```

**前三支各有分工**：串 → `T::from(String)`；对象 → 交给 `T` 自己的 `Deserialize`；整数 → `to_string()` 之后当串。

**第四支「把它交给 `MapAccessDeserializer`」是这一步的技巧**：访问者手里只有一个 `MapAccess`（一个逐键取值的游标），而 `T` 的 `Deserialize` 要一个 `Deserializer`。**`MapAccessDeserializer` 把游标包成一个反序列化器**——于是「整块读」变成「交给 `T` 读」。

**而小数（`f64`）没有 `visit_f64`**——注释写明「Floats are not supported」。于是遇到小数走 `serde` 的默认「这个类型不接受」错误。

### 为什么不用 `untagged`

那句注释「We don't use untagged enum to support this, in order to keep good errors」——**理由是报错信息**。

`untagged` 枚举的报错是「这个值不匹配任何变体」——**不告诉你它期望什么**。而手写访问者里的 `expecting` 会给出：

```
formatter.write_str(&format!("string or map to deserialize {type_str}."))
```

**这就是那句 `expecting` 的输出**：具体类型名 `T` + 「string or map」——于是报错能说清「你给了一个整数，但我要一个字符串或对象」。

<figure class="wiki-viz" data-viz="quickwit-f32-string-or-struct" data-kind="flow-chart" data-title="一个查询可以写纯糖也可以写满"></figure>

### `NotNaNf32` 挡住 NaN

```
#[derive(Serialize, Deserialize, Debug, Copy, Clone, PartialEq)]
#[serde(into = "f32", try_from = "f32")]
pub struct NotNaNf32(f32);
```

**两条 `serde` 注解让它借 `f32` 的序列化**——`into` 说明「转出去时变成 `f32`」（用 `From<NotNaNf32> for f32`）；`try_from` 说明「转进来时试一下，可能失败」（用 `TryFrom<f32>`）。

`TryFrom` 的实现就一句判断：

```
if possibly_nan.is_nan() { return Err("NaN is not supported as a boost value"); }
Ok(NotNaNf32(possibly_nan))
```

**于是 `NaN` 在反序列化那一刻就被拒**、错误消息说明是 boost 值。

**注意 `#[derive(... PartialEq)]` 与手写 `impl Eq for NotNaNf32 {}`**——**`Eq` 是手写的**：因为 `f32` 不实现 `Eq`（它不满足自反性——`NaN != NaN`）。**但没有 `NaN` 了、反射性就成立**——于是手写一个空 `impl Eq` 是安全的。**这条是「用一个包装类型把 `f32` 补成 `Eq`」的常见做法。**

<figure class="wiki-viz" data-viz="quickwit-f32-not-nan-wrap" data-kind="matrix-grid" data-title="NotNaNf32 的四种转换"></figure>


把这两层放在一起看，这一页的主题是**「在一个类型边界上把不想要的值挡住」**：`StringOrStruct` 挡住它不接受的形状、`NotNaNf32` 挡住 `NaN`。

`NotNaNf32` 的 `TryFrom` 那个错误类型是一个静态字符串——**说明为什么不接受**。**于是调用方拿到的是那句英文。**

`visit_i64` 与 `visit_u64` 两个方法各自把整数转成字符串——**这一对覆盖了有符号与无符号两种整数的 token**。

`NotNaNf32` 与 `StringOrStructForSerialization` 都在 `quickwit-query` 这个 crate——**一个查询解析库**。

`visitor.rs` 里那个 `visit_bool_query` 的 `chain` 四连——**四种子句各是一条迭代器**。

`visitor.rs` 里那六个访问方法——**它们各接受一种查询节点**。

`StringOrStructForSerialization` 只用在「解」这一侧——**它不带 `Serialize` 派生**。
## 数据结构长什么样

### `StringOrStructForSerialization` 的类型参数

| 项 | 值 |
|---|---|
| 类型参数 | `T` |
| 约束一 | `T: From<String>`——能从串造 |
| 约束二 | `for<'de2> T: Deserialize<'de2>`——能按对象解 |
| 字段 | `inner: T`（`pub`） |
| 壳的可见性 | `pub(crate)` |

**两条约束正好对应访问者的两支**：`visit_str` 要 `From<String>`、`visit_map` 要 `Deserialize`。

**`pub inner` 说明这层壳只是一道「接解析的闸」**——过了这道闸、调用方拿到的是那个 `T`。

### `StringOrStructVisitor<T>` 只带一个 `PhantomData<T>`

```
struct StringOrStructVisitor<T> { phantom_data: PhantomData<T> }
```

**它不持任何字段——`PhantomData<T>` 只为了「这个结构体泛型于 `T`」**。因为 `Visitor::Value = T` 这个关联类型要写 `T`，而结构体自己需要用到 `T`。

**`PhantomData` 的构造用 `Default::default()`**——它在 `string_or_struct` 里。

### `NotNaNf32` 的两个常量与两个转换

`ZERO` 与 `ONE` 两个常量（`0.0f32` 与 `1.0f32`）——**给「没有放权的 boost」用一个默认的一**。

`From<NotNaNf32> for f32`（解包）与 `TryFrom<f32> for NotNaNf32`（包起来、判 NaN）——**这个不对称契合 `serde` 那两条注解**。


### `Visitor` 这个 trait 的默认拒绝

一个访问者要实现的那些 `visit_*` 方法——**每个都有一份「默认拒绝」的实现**（返回一条「invalid type」错误）。

于是**只实现四支意味着另外的输入都会得到那条默认拒绝**——**`visit_f64` 没实现、于是小数被拒**。这条「默认拒绝」的说法并不需要作者写 `visit_f64`；**省略就是拒绝**。

### `PhantomData` 为什么必要

那个访问者结构体 `StringOrStructVisitor<T>` **只在类型层面用到 `T`**（作为 `Visitor::Value = T` 与方法的返回类型）。**若结构体里没有 `T`，编译器会报「类型参数 T 未被使用」。**

**`PhantomData<T>` 零大小、不占内存**——它存在的唯一目的就是「告诉编译器这个结构体泛型于 T」。

### `NotNaNf32` 的 `Copy` 与 `Clone`

它 `#[derive(... Copy, Clone ...)]`——**因为里面那个 `f32` 是 `Copy`**。于是按值传它的代价只是复制四个字节。

**`ZERO` 与 `ONE` 两个常量也是按值可用的**——因为 `Copy`。**这条让「默认的 boost」可以用常量表达。**

`StringOrStructForSerialization` 有个 `pub inner: T`——**这层壳只包一个字段**。

`StringOrStructForSerialization` 的 `#[derive(Deserialize)]` 是唯一的派生——**它不需要 `Serialize`**：它只用在「解」这一侧。

`string_or_struct` 里那个 `StringOrStructVisitor { phantom_data: Default::default() }`——**就是用默认值造一个空壳**。

`NotNaNf32` 只有 `ZERO` 与 `ONE` 两个常量——**没有别的预设**。

`NotNaNf32` 是个元组结构、一个字段——**它的字段是私有的**（没有 `pub`）。

两个类型都是 `pub`（`NotNaNf32` 与 `StringOrStructForSerialization` 的 `pub(crate)`）——**一个对外、一个 crate 内**。

`NotNaNf32` 派生了 `Debug` 与 `PartialEq`——**可以打印、可以比较**。

两个类型都只一个字段——**一个放 `T`、一个放 `f32`**。

**这条 `PhantomData` 与那个壳类型的关系**：一个是给编译器的、一个是给 serde 的。

`NotNaNf32` 的 `ZERO` 与 `ONE` 是用字面量直接写的——**没有调 `TryFrom`**。

以及`NotNaNf32` 的元组结构就一个字段：那个计权的浮点值。

两个类型都不带生命周期参数——**它们是拥有自己数据的**。
## 怎么实现的

### `expecting` 里的 `type_name::<T>()`

```
let type_str = std::any::type_name::<T>();
formatter.write_str(&format!("string or map to deserialize {type_str}."));
```

**`type_name::<T>()` 给出那个类型在源码里的名字**（一个字符串）——**于是报错消息里会出现具体是哪个查询类型**。**这条就是「good errors」的体现**：不只说「期望 string 或 map」，还说「为了造哪种」。

### `deserialize_any` 与「必须由它自己决定」

`string_or_struct` 调的是 `deserializer.deserialize_any(...)`——**`any` 的含义是「让反序列化器自己看下一个 token 是什么、然后调对应的 `visit_*`」**。

**这与 `deserialize_struct` 之类不同**——那些是在「已经知道是对象」的前提下读。**而这里不知道**，所以要说 `any`。**代价是 `deserialize_any` 不被所有格式支持**（有些格式无法自描述）——**但 JSON 支持**。

### 一个查询两种写法的外部理由

`lib.rs` 里那段文件级注释说明了这个查询 DSL 的取向：

> 「QueryDSL partially compatible with Elasticsearch/Opensearch QueryDSL」

**「partially compatible」**——部分兼容 ES/OpenSearch 的 QueryDSL。**而 `string_or_struct` 正是那种「ES 也支持两种写法」的兼容点**。

`lib.rs` 里还有一句给维护者的注释：「as you add queries in this file please insert it in the order of the OpenSearch 2.6 documentation」——**它用文档顺序约束模块声明顺序**。


`visitor.rs` 里那个 `QueryDslVisitor` 是另一个访问者——**它不是做解析，而是遍历一棵查询树**。

`visitor.rs` 里那六个默认实现里只有 `visit_bool_query` 有递归——**它把四个子列表 `chain` 起来逐个 `visit`**。

`visitor.rs` 里那六个 `visit_*` 默认实现都返回 `Ok(())`——**它们什么都不做、只是「已访问过」**。

`lib.rs` 里那句「partially compatible」——**「部分」二字说明它们只实现了一部分 ES 的查询 DSL**。

`visitor.rs` 的 `visit` 那个方法把六个变体各派到一个 `visit_*` 方法——**它是一个分发器**。

`lib.rs` 里那句「has a nicer structure than that of ES」——**注释说明了为什么按 OpenSearch 的文档排**。
## 一次操作里数据怎么变

设 JSON 里那个字段的值是 `"my query"`（一个串）：`deserialize_any` 看到字符串 → 调 `visit_str` → `T::from("my query".to_string())` → 得到那个查询对象。

若是 `{"query": "my query", "default_operator": "OR"}` 这个对象：`deserialize_any` 看到 map → `visit_map` → `MapAccessDeserializer::new(map)` 包成反序列化器 → `T::deserialize` 读它的字段 → 得到同一个类型。

若是整数 `42`：`visit_i64` 或 `visit_u64` → `to_string()` 得 `"42"` → 当成串 → `T::from("42")`。

若是小数 `1.5`：没有 `visit_f64` → `serde` 报「invalid type: floating point, expected string or map to deserialize <类型名>」。

再看 `NotNaNf32`：若 JSON 给 `1.5`，`try_from(1.5f32)` → 不是 `NaN` → `Ok(NotNaNf32(1.5))`。若给 `NaN`：返回 `Err` → 反序列化失败、错误消息是「NaN is not supported as a boost value」。


第六条是「值是一个布尔」：访问者没有 `visit_bool` → `serde` 的默认拒绝 → 报 invalid type。

第七条是「值是一个数组」：访问者没有 `visit_seq` → 同样被拒。**只有三支能进（串、整数、对象）。**

第八条是「值是空」：访问者没有对应的 `visit_*` → 被拒。**空值不是合法的查询串。**

第九条是「整数是负数」：`visit_i64` 接受负数、转成带负号的串 → `T::from("-42")`。**负数也当查询串。**

第十条是「给 `NotNaNf32` 一个 infin」：无穷不是 `NaN` → 通过。**无穷可以被接受。**

第十一条是「往返」：`NotNaNf32` → `f32` → `NotNaNf32` 对任何非 `NaN` 的值成立。**因为 `TryFrom` 只在 `NaN` 上失败。**

第十二条是「值是空串」：`visit_str("")` → `T::from("".to_string())` → **空查询串也交给 `T` 去决定。**

第十三条是「同一个串两次解」：先走 `visit_str` 得到 `T`，再用对象形式写同一句话走 `visit_map`——**两种写法得到同一个 `T`（若那些字段都给了默认值）。**

第十四条是「一个对象里有多余字段」：`T::deserialize` 自己决定是忽略还是报错——**这一层不替它决定。**

第十五条是「`NotNaNf32` 从 `0.0` 构造」：通过；`-0.0` 也通过——**两者不相等（`0.0 == -0.0` 在 IEEE 里为真，但按位不同）**。**这条不是本页重点、但要知道。**

第十六条是「`NotNaNf32` 的 `ZERO` 常量」：它是 `0.0f32`——**用「常量」而非「默认值」表达「没有放权时取零」。**

第十七条是「整数与对象两种写法并存」：拜访者两个都能走——**同一字段可写 `42` 也可写 `{"query": "42"}`**。


第十八条是「把 `T` 写成一个查询对象」：它也可能是反序列化里报错的那种——**这层壳不替它兜底。**

第十九条是「字段值是小数的整数形态（`1.0`）」：它是浮点、走 `visit_*` 之外的路径——**被拒。**
## 关键取舍

- **手写访问者而不是 `untagged` 枚举。** 报错信息更好；代价是多写几十行。
- **`deserialize_any`。** 不预先知道形状；代价是只支持自描述格式。
- **`visit_map` 交给 `MapAccessDeserializer`。** 复用 `T` 自己的解；代价是那块实现看不到。
- **整数也接受（转成串）。** 宽容；代价是「`42` 被当成查询串」这条可能令人意外。
- **小数不接受。** 明确排除；代价是报错时要写清。
- **`expecting` 里带 `type_name::<T>()`。** 报错指名道姓；代价是依赖类型名这个字符串。
- **`NotNaNf32` 借 `f32` 的 `serde` 实现。** 少写两个实现；代价是两次转换。
- **手写 `impl Eq`。** 有了「没有 NaN」就可以；代价是「谁保证里面不是 NaN」——靠 `TryFrom` 这个唯一的入口。


八条取舍的共同背景是**这是一段查询 DSL 的反序列化**：一个查询对象可以被写成多种形状。于是「接受哪些形状」「怎么报错」都要精心决定。

另一条：**`visitor.rs` 那个遍历查询树的访问者与这个解析访问者不是同一个**——一个读 JSON、一个走 AST。
## 边界与常见误解

- **小数被拒。** 没有 `visit_f64`。
- **整数被当字符串。** 于是 `42` 是一个合法查询串。
- **`untagged` 被刻意排除。** 理由是报错信息。
- **`NotNaNf32` 的 `Eq` 是手写的。** `f32` 自己不是 `Eq`。
- **`NotNaNf32` 的唯一构造入口是 `TryFrom`。** 所以「不会含 NaN」靠它保证。
- **`deserialize_any` 不适用于所有格式。** JSON 可以。
- **`for<'de2> T: Deserialize<'de2>`** 是高阶生命周期约束。不能写成单个 `'de`。

- **布尔与数组都被拒。** 访问者没有对应的 `visit_*`。
- **「省略即拒绝」。** 没实现的 `visit_*` 走 `serde` 的默认拒绝实现。
- **空值被拒。** 没有对应的 `visit_*`。
- **负整数也可当查询串。** `visit_i64` 的 `to_string()`。
- **无穷可以。** 只有 `NaN` 被拒。
- **非 `NaN` 的往返成立。** `TryFrom` 只在 `NaN` 上失败。
- **空串交给 `T` 决定。** 访问者不挡它。
- **访问者只实现四个 `visit_*`。** 别的都走默认拒绝。
- **两种写法可得到同一个 `T`。** 当对象那侧的字段都有默认值。
- **`quickwit-query` 是查询解析库。** `NotNaNf32` 与这个壳都在里面。
- **多余字段的处理由 `T` 决定。** 这层不替它决定。
- **`NotNaNf32` 没别的预设。** 只有零与一。
- **`NotNaNf32` 的字段是私有的。** 只能经 `TryFrom` 造。
- **`±0.0` 都通过。** 只有 `NaN` 被拒。
- **`ZERO`/`ONE` 两个常量都是字面量。** 不是构造出来的。
- **`NotNaNf32` 是公开类型、壳是 crate 内。** 可见性不同。
- **`42` 与 `{"query": "42"}` 等价。** 两条支各到同一个 `T`。
- **`NotNaNf32` 的 `Debug` 与 `PartialEq` 都派生了。** 可打印、可比。
## 源码落点

- [`StringOrStructForSerialization` 的壳](/D:/opensource-repos/search/quickwit/quickwit/quickwit-query/src/elastic_query_dsl/string_or_struct.rs#L33-L41)：`#[serde(transparent)]`、`deserialize_with = "string_or_struct"`、两条 `where` 约束（含 `for<'de2>`）。
- [`string_or_struct` 与 `deserialize_any`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-query/src/elastic_query_dsl/string_or_struct.rs#L48-L58)：`deserializer.deserialize_any(StringOrStructVisitor { phantom_data: Default::default() })`。
- [`expecting` 的品牌名](/D:/opensource-repos/search/quickwit/quickwit/quickwit-query/src/elastic_query_dsl/string_or_struct.rs#L64-L68)：`type_name::<T>()` 与那个 format 串。
- [四支访问者](/D:/opensource-repos/search/quickwit/quickwit/quickwit-query/src/elastic_query_dsl/string_or_struct.rs#L70-L85)：`visit_i64`/`visit_u64` 的 `to_string()`、`visit_str` 的 `T::from(...)`、`visit_map` 的 `MapAccessDeserializer`。
- [为什么不用 `untagged` 的注释](/D:/opensource-repos/search/quickwit/quickwit/quickwit-query/src/elastic_query_dsl/string_or_struct.rs#L21-L31)：两句「The point of ... is to support」、「We don't use untagged enum ... to keep good errors」、「adapted from serde.rs/string-or-struct.html」。
- [`NotNaNf32` 与 `Eq`](/D:/opensource-repos/search/quickwit/quickwit-query/src/not_nan_f32.rs#L18-L43)：`#[serde(into = "f32", try_from = "f32")]`、`ZERO`/`ONE`、`From` 的两行、`TryFrom` 的 `is_nan()` 与 `Err`、手写 `impl Eq`。
- [两种写法的文档](/D:/opensource-repos/search/quickwit/quickwit/quickwit-query/src/lib.rs#L14-L21)：`QueryDSL partially compatible with Elasticsearch/Opensearch QueryDSL`、那句「insert it in the order of the OpenSearch 2.6 documentation」。
- [访问者与它的默认实现](/D:/opensource-repos/search/quickwit/quickwit/quickwit-query/src/elastic_query_dsl/visitor.rs#L22-L89)：`visit` 的六个分支、`visit_bool_query` 的四条链 `iter().chain(...)`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-query/src/elastic_query_dsl/string_or_struct.rs`、`not_nan_f32.rs`、`lib.rs`、`visitor.rs`，本页所有符号的出处。
- [Serde 的「string-or-struct」写法](https://serde.rs/string-or-struct.html)：本页那份注释自己引用的来源。

## 与主核 / AI 的关系

这是「一个值可以是两种形状」的一组做法：手写访问者、`deserialize_any`、把 `MapAccess` 包成反序列化器，以及另一个把 `f32` 补成 `Eq` 的包装。需要记住的三条边界是——小数被明确拒绝、`NotNaNf32` 的 `Eq` 是手写的（靠「没有 NaN」成立）、以及 `untagged` 被刻意排除。把第一条当成「数字都行」，会在一个写了小数的查询上得到一条类型不符的错误。
