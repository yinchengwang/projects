---
project: meilisearch
feature: setting-maps-defaults-and-enabled-flags
title: "几份「按字段配置」的小表怎么兜底：排序表先找字段、找不到找星号；两张布尔开关表用同一个「读不到就用默认」的写法；以及一张从字段号到权重的映射"
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/order_by_map.rs
    symbols: [OrderByMap, get, insert, Default, FromIterator, IntoIterator, Deserialize, OrderBy, Lexicographic]
  - path: crates/milli/src/disabled_typos_terms.rs
    symbols: [DisabledTyposTerms, disable_on_numbers, disabled_typos_terms, put_disabled_typos_terms, is_exact, Index]
  - path: crates/milli/src/word_position_enabled.rs
    symbols: [WordPosition, enabled, word_position, put_word_position, Default]
  - path: crates/milli/src/foreign_key.rs
    symbols: [ForeignKey, foreign_index_uid, field_name, put_foreign_keys, delete_foreign_keys, foreign_keys]
  - path: crates/milli/src/fieldids_weights_map.rs
    symbols: [FieldidsWeightsMap, insert, remove, weight, ids, from_field_id_map_without_searchable, FieldsIdsMap, FieldId, Weight]
---

# 几份「按字段配置」的小表怎么兜底：排序表先找字段、找不到找星号；两张布尔开关表用同一个「读不到就用默认」的写法；以及一张从字段号到权重的映射

## 先讲个场景

索引里有一批「按字段配置」的小设置：每个字段用什么排序方式、哪些词跳过拼写纠正、要不要存词位置、权重多少。**它们都不是一张大表，而是各占一个小文件**。

**问题在于兜底**：用户没配的东西该怎么取值？这四页里有三种不同的兜底办法。


第二层麻烦是**「这些表各存在哪儿」**：它们不是内存里的结构、而是写进同一个库的几条键。

第三层是**「一张表要不要给一个通配项」**：给了、查询就永远有答案。

**三种兜底最后都落到「有一个明确的默认值」上。**

**它们都是「小到可以放进一个文件」的设置表。**

**它们的共同点是「缺省必须有意义」**——没有一条是「没有就用零」。

**一句话：用户不配，也得有个对的默认。**

**一句概括就是：用户不配，也得有个对的默认值。**
## 一句话职责

`OrderByMap` 是一个 `HashMap<String, OrderBy>`，`get` 先按字段名找、找不到再找 `"*"`、再没有就用 `OrderBy::default()`。`DisabledTyposTerms` 与 `WordPosition` 各是一个只带一个 `bool` 的结构，读取时走同一个「`get` 之后 `unwrap_or_default()`」的写法。`FieldidsWeightsMap` 是「字段号 → 权重」的映射，并有一个「没有可搜索字段时」的构造入口。

## 机制是什么

### 排序表的三层兜底

```
pub fn get(&self, key: impl AsRef<str>) -> OrderBy {
    self.0.get(key.as_ref()).copied()
        .unwrap_or_else(|| self.0.get("*").copied().unwrap_or_default())
}
```

**三层**：先按字段名找 → 找不到就按 `"*"` 找 → 还没有就用 `OrderBy` 的默认值。

**`copied()` 把 `Option<&OrderBy>` 变成 `Option<OrderBy>`**——因为它是 `Copy` 的类型。**`unwrap_or_else` 里那个闭包才做第二层查找**——**于是「找星号」这件事只在第一层失败时才发生。**

**而通配那条在两条路里都会被补上**：

- **`Default` 实现**：先 `HashMap::new()`、插一条 `("*", OrderBy::Lexicographic)`；
- **`Deserialize` 实现**：读完映射后 `map.0.entry("*".to_string()).or_insert(OrderBy::default())`。

**`entry(...).or_insert(...)` 是「有就跳过、没有就插」**——**这条让「用户没写星号」不可能出现。** **两条兜底分别服务「新建的表」与「读回来的表」。**

**注意 `Default` 里写的是 `Lexicographic`，而 `Deserialize` 里写的是 `OrderBy::default()`**——**如果 `OrderBy` 的默认值不是 `Lexicographic`，两条路径的行为就不一样**。**本页无法确认 `OrderBy::default()` 到底是哪个**——只能指出这个不一致之处。

<figure class="wiki-viz" data-viz="meili-f49-order-by-map-wildcard" data-kind="flow-chart" data-title="一条缺省键兜底一切查询"></figure>

<figure class="wiki-viz" data-viz="meili-f49-two-bool-switches" data-kind="matrix-grid" data-title="两张布尔开关：一个默认关、一个默认开"></figure>

### 两张布尔表用同一种写法

`DisabledTyposTerms { disable_on_numbers: bool }` 与 `WordPosition { enabled: bool }` 的读取函数几乎是同一份：

```
self.main.remap_types::<Str, SerdeJson<DisabledTyposTerms>>()
    .get(txn, main_key::DISABLED_TYPOS_TERMS)
    .map(|option| option.unwrap_or_default())
```

**`.map(|option| option.unwrap_or_default())`**——**`get` 返回 `Option<T>`、`map` 之后变成 `Option<T>`（已替换）**。**于是「键不存在」与「键存在但反序列化失败」被分开**：前者给默认值、后者向上抛错误（因为 `get` 的错误已经包在 `heed::Result` 里）。

**两条的默认值不同**：

| 结构 | 字段 | 默认值来源 |
|---|---|---|
| `DisabledTyposTerms` | `disable_on_numbers` | `#[derive(Default)]` → `false` |
| `WordPosition` | `enabled` | 手写 `Default` → `true` |

**`WordPosition` 手写了一个 `impl Default { Self { enabled: true } }`**——**因为它的名称是「词位置」、默认应当开着。** **而 `DisabledTyposTerms` 用派生的 `Default`（`bool` 默认是 `false`）。**——于是「默认不跳过数字的拼写纠正」。

**两个结构的序列化都用 `#[serde(rename_all = "camelCase")]`**——**于是 JSON 里的键是驼峰。

### `is_exact` 一个「全部满足」

```
self.disable_on_numbers && word.chars().all(|c| c.is_numeric() || c.is_ascii_punctuation())
```

**`&&` 两个条件**：开关开着**并且**这个词的每个字符都是数字或 ASCII 标点。**`all` 对空串返回真**——**于是空串在开关开着时也算「精确」（跳过纠正）**。**这条值得记：空词会被当成只有数字与标点。**

关于对称性：`is_numeric` 是「Unicode 数字」，`is_ascii_punctuation` 只认 ASCII 标点。**于是「中文标点」既不算数字也不算 ASCII 标点**——**一个只由中文标点组成的词不会进这一支。**

### 外键表：一个带注解的请求类型

`ForeignKey { foreign_index_uid: String, field_name: String }` 上面有两条注解：`#[routes::request(setting, no_error)]` 与两个字段上的 `#[request(required)]`。

**`routes::request` 是一个把结构体变成可反序列化请求的宏**——**`no_error` 的说法是「解析不报错」。** **两个字段都标 `required`**——**缺一个就不能构造。**

存储上它是：`put_foreign_keys` 把 `&[ForeignKey]` 用 `SerdeJson` 写进 `main_key::FOREIGN_KEYS_KEY`；`delete_foreign_keys` 用 `remap_key_type::<Str>().delete(...)`（**返回 `bool`、表示有没删掉东西**）；`foreign_keys` 读出来、`unwrap_or_default()` 得一个空 `Vec`。

**于是它是一整条记录（一个数组），不是逐字段的键**——与前三张表不同。

### 权重映射：没有可搜索字段时的一支

```
pub fn from_field_id_map_without_searchable(fid_map: &FieldsIdsMap) -> Self {
    FieldidsWeightsMap {
        map: fid_map.iter()
            .filter(|(_fid, name)| !crate::is_faceted_by(name, RESERVED_VECTORS_FIELD_NAME))
            .map(|(fid, _name)| (fid, 0))
            .collect(),
    }
}
```

**注释写「Should only be called in the case there are NO searchable attributes」**——**这条只在「一个可搜索字段都没有」时用。** **于是它把所有字段（除那个保留的向量字段）都打上权重 0。**

**`is_faceted_by(name, RESERVED_VECTORS_FIELD_NAME)` 过滤掉「本身就带着向量保留名」的字段**——**于是向量字段不参与权重。**


把这几张放在一起看，这一页的主题是**「小设置的三种兜底」**：通配键、读不到给默认、以及「没有」与「零」分开。

`DisabledTyposTerms` 那个名字里的「disabled」——**它记的是「关掉了什么」，于是 `disable_on_numbers` 为真表示「数字不纠正」。**

而 `WordPosition` 的名字是正向的（「词位置」）、`DisabledTyposTerms` 是反向的（「禁用的纠正项」）——**两个命名的方向相反**。

`ForeignKey` 的 `field_name` 注释说它是「当前索引文档里存外键文档号的那个字段名」——**于是外键是靠一个字段指过去的。**
## 数据结构长什么样

### `OrderByMap` 是一个元组结构、包着一个映射

**`pub struct OrderByMap(HashMap<String, OrderBy>)`**——**字段私有的元组结构**。**于是外部只能经 `get`/`insert` 访问。**

**它 `#[derive(Serialize, Clone, Debug, PartialEq)]`、但 `Deserialize` 是手写的**——**因为要在读之后补星号。** **`FromIterator` 与 `IntoIterator` 都实现了**（后者返回 `hash_map::IntoIter`）。

| 方法 | 签名 |
|---|---|
| `get` | `&self, key: impl AsRef<str> -> OrderBy` |
| `insert` | `&mut self, key: String, value: OrderBy -> Option<OrderBy>` |

**`get` 接受 `impl AsRef<str>`**——于是 `&str`、`String` 都能传。**`insert` 只接受 `String`**——**不是 `impl Into<String>`**，调用方要自己转。

### 两张布尔表的三个函数

每张表都有三样：一个读取（`&self`，拿 `&RoTxn`）、一个写（`pub(crate)`，拿 `&mut RwTxn`）、以及那个字段。

**`put_*` 是 `pub(crate)` 的**——于是只有 crate 内能写。**读的是 `pub`**——外面能读。

**`idx` 的 `remap_types::<Str, SerdeJson<T>>()`**——**键类型是 `Str`、值类型是「用 `serde_json` 编的 `T`」**。**于是这些设置在库里就是一个 JSON 字符串。

### `FieldidsWeightsMap` 与它的四个操作

字段 `map: HashMap<FieldId, Weight>`，派生 `Debug`/`Default`/`Serialize`/`Deserialize`。

`insert` 返回旧值（`Option<Weight>`）；`remove` 也返回旧的；`weight(fid)` 用 `get(...).copied()`；`ids()` 用 `map.keys().copied()` 返回一个迭代器。

**`weight` 返回 `Option`**——**于是「这个字段没有权重」与「权重是 0」是两件事**（后者给 `Some(0)`）。


### 这四张表「谁写、谁读」

| 表 | 写 | 读 |
|---|---|---|
| `OrderByMap` | 由设置更新流程经 `insert` | 由排序逻辑 `get` |
| `DisabledTyposTerms` | `put_disabled_typos_terms`（`pub(crate)`） | `disabled_typos_terms`（`pub`） |
| `WordPosition` | `put_word_position`（`pub(crate)`） | `word_position`（`pub`） |
| `ForeignKey` | `put_foreign_keys` / `delete_foreign_keys` | `foreign_keys` |

**两张布尔表的「写是 crate 内、读是公开」这一对**——**外面只能读、改必须走设置更新的那条路**。

### 键在库里是 JSON 字符串

**`remap_types::<Str, SerdeJson<T>>()` 让值按 JSON 存在**——**于是同一张 LMDB 表里可以放很多种结构**，键只是区分。**代价是每次读都要解一遍 JSON。**

以及 `OrderByMap` 的元组字段是 `HashMap`——**无序**。**于是遍历它的次序不定。**

四份小设置、四个文件——**它们之间没有互相引用。**

### `OrderBy` 是一个小枚举

`OrderByMap` 的值是 `OrderBy`，它有 `Lexicographic` 等取值。**本页只确认两个名字**：`Lexicographic`（`Default` 里写死的那条）与 `default()`（`Deserialize` 里补的那条）。**枚举的完整取值本页不展开**——那是排序那一组页的范围。

### 一个对比：谁带通配项

**只有 `OrderByMap` 带通配项 `"*"`**——另三张都没有。**于是它们的「缺省」只能来自类型默认**（`unwrap_or_default`）、而不是来自一条特设的键。

**两条路的差别在于**：通配键是「用户可以配的一个键」、类型默认是「用户配不到的东西」。**前者还能被用户覆盖、后者不能。**

### `FieldId` 与 `Weight` 都是窄类型

`FieldId` 是 `u16`（`lib.rs` 里那句 `pub type FieldId = u16`），而 `Weight` 是一个小的数值类型。**于是这张表的键空间有限。**

**`from_field_id_map_without_searchable` 给每个字段的权重都是字面量 0。**

### 五份结构的体积对照

**布尔表最轻**（一个 `bool`）、**外键表一条记录装两个串**、**权重表是一个映射**、**排序表也是一个映射**。**它们在库里都以 JSON 存**；体积差异于是被 JSON 抹平。
## 怎么实现的

### `Deserialize` 手写的那一段

```
let mut map = Deserialize::deserialize(deserializer).map(OrderByMap)?;
map.0.entry("*".to_string()).or_insert(OrderBy::default());
Ok(map)
```

**第一步把「一个普通映射」读成 `OrderByMap`**（`map(OrderByMap)` 那个函数指针）。**第二步补星号。** **`?` 让反序列化的错往上传。

**注意它先读成映射、再改**——**没有为「星号缺失」写一个 `Default` 走的值**，而是显式补一条。**这与 `Default` 那条形成两个独立的来源。**

### 两个「读不到的路径」共用一个句子

`disabled_typos_terms` 与 `word_position` 的函数体只差键名与类型——**这是「同一个写法套两次」的重复。** **它的好处是行为一致（都是 `unwrap_or_default`）；代价是改一处要改两处。**


`externals` 那份外键表在写时是整个数组替换——**没有「改其中一条」的接口**。

`FieldidsWeightsMap` 的 `ids` 返回一个借用 `self` 的迭代器——**它带一个省略的生命周期标注。**

`put_disabled_typos_terms` 里两个 `?`——**第一个在 `put` 之后、第二个没有**（因为 `Ok(())` 是直接写的）。**实际只有一个 `?`。**

`from_field_id_map_without_searchable` 那个注释里用大写写的「NO searchable attributes」——**强调只在这种情况调。**
## 一次操作里数据怎么变

先看 `OrderByMap`。设用户配了 `{"title": "asc", "*": "desc"}`（简写的示意）。`get("title")` 找到第一条、返回它。`get("body")` 找不到 → 找 `"*"` → 找到、返回 `desc`。

若用户只配了 `{"title": "asc"}`：反序列化时补上 `"*" → OrderBy::default()`。于是 `get("body")` 得那条默认。

若用户配了 `{"*": "asc"}`：`entry(...).or_insert(...)` 见键已在 → **不覆盖**——用户的那条留下。

再看 `DisabledTyposTerms`：库里没这个键 → `get` 返回 `None` → `unwrap_or_default()` → 得 `disable_on_numbers = false`。若库里有一条 `{"disableOnNumbers": true}`（驼峰）→ 读出来、得真。

`is_exact("12345")`：开关真、且每个字符都是数字 → 真。`is_exact("12-34")`：`-` 是 ASCII 标点 → 仍真。`is_exact("abc")`：`a` 不是数字也不是 ASCII 标点 → 假。`is_exact("")`：`all` 对空返回真 → **开关真时为真。**

`WordPosition`：库里没键 → `unwrap_or_default()` → 走手写 `Default` → `enabled = true`。**于是「默认存词位置」这件事**由那个手写 `Default` 决定。

最后看 `FieldidsWeightsMap`：用户设了三个可搜索字段的权重 → `insert` 三条。若某次导入把某个字段删了 → `remove(fid)` 返回旧权重。`weight(fid)` 对没进表的字段返回 `None`——**`FidGraph` 那边遇到就会记一条「缺权重」的告警。**


第六条是「`OrderByMap::insert` 覆盖一个已有键」：返回旧值 `Some(old)`——**于是调用方知道被换掉了什么**。

第七条是「`from_field_id_map_without_searchable` 遇到向量字段」：`is_faceted_by(name, RESERVED_VECTORS_FIELD_NAME)` 为真 → 过滤掉、不进权重表。

第八条是「`foreign_keys` 读一个没写过的库」：`get` 返回 `None` → `unwrap_or_default()` → **一个空数组**。**于是「没配外键」与「配了空数组」读出来一样。**

第九条是「`delete_foreign_keys` 删一个不存在的键」：`delete` 返回 `false`——**这个 `bool` 表示有没有删掉东西。**

第十条是「`OrderByMap` 用一个不存在的键去 `get`、且表里连星号都没」：理论上有三层兜底，**但若星号也缺、`unwrap_or_default()` 会给出类型的默认值**。**这条是「兜底的最后一层」。**

第十一条是「`FieldidsWeightsMap::remove` 删一个不存在的字段号」：返回 `None`——**「没删到」与「删到一个值为空」区分不了**（因为值不可能为空）。

第十二条是「`is_exact` 收到只由数字组成的串、但开关为假」：`&&` 短接 → 假。**开关关着就一律不跳过。**

第十三条是「用户把星号配成某个值」：`entry(...).or_insert(...)` 见键已在 → 用户那条留下、`Deserialize` 那条不生效。

第十四条是「同一张表里存两次不同结构」：**键不同就互不干扰**——这是「小设置共用一张表」的前提。
## 关键取舍

- **排序表三层兜底。** 用户只需配想覆盖的；代价是「找不到」与「配了通配」不区分。
- **星号在两条路里都补。** `Default` 与 `Deserialize` 各补一次；代价是两处默认值可能不一致。
- **`Deserialize` 手写。** 为了补星号；代价是多一段代码。
- **布尔表用 `unwrap_or_default`。** 缺键给默认；代价是「配了但坏了」会报错、与缺键不同。
- **`WordPosition` 手写默认 `true`。** 语义上应该开；代价是与 `DisabledTyposTerms` 的派生默认不一致。
- **写函数是 `pub(crate)`。** 外面不能改；代价是测试也得在 crate 内。
- **外键表存一整条数组。** 一次读写整组；代价是不能单条改（只能整体替换或全删）。
- **权重映射 `weight` 返回 `Option`。** 「没有」与「零」可分；代价是调用方要处理 `None`。


八条取舍的共同背景是**这些都是「用户可能配也可能不配」的设置**：于是每个读的地方都必须有一个明确的默认。

再看 `OrderByMap` 的 `PartialEq`——**它派生了相等**，于是两份表能直接比。
## 边界与常见误解

- **`get` 找不到字段会退回星号那条。** 不是返回错误。
- **星号那条不会缺。** 两条路都补。
- **`is_exact` 对空串返回真（若开关开着）。** `all` 对空集合真。
- **`is_exact` 的标点只认 ASCII 标点。** 中文标点不在内。
- **`FieldidsWeightsMap::weight` 的 `None` 与 `Some(0)` 不同。** 前者「没配」、后者「权重零」。
- **外键表是一整条数组。** 不能单条改。
- **两张布尔表的默认值不同。** 一个假、一个真。

- **`put_*` 都返回 `heed::Result<()>`。** 调用方要处理错误。
- **`insert` 返回旧值。** 覆盖时可知道原值。
- **`delete_foreign_keys` 的 `bool` 表示「有没删掉」。** 不是成败。
- **没配外键与配空数组读出来一样。** 都是空数组。
- **`remove` 删不到返回 `None`。** 不是报错。
- **星号也缺时用类型默认。** 这是最后一层。
- **开关为假时 `is_exact` 一律为假。** `&&` 短接。
- **`OrderBy` 的完整取值不在本页。** 只确认两个名字。
- **只有排序表带通配键。** 另三张靠类型默认。
- **用户能覆盖星号那条。** `or_insert`。
- **`FieldId` 是 `u16`。** 于是字段数量有上限。
- **不同键的结构共用一张表。** 键区分。
- **布尔表最轻。** 只有一位信息。
- **体积差异被 JSON 抹平。** 都以 JSON 存。
- **库里的设置都是 JSON 串。** 每次读要解一遍。
- **`put_*` 只有 crate 内可见。** 外面只读。
## 源码落点

- [`OrderByMap` 的结构与 `get` 的两层查找](/D:/opensource-repos/search/meilisearch/crates/milli/src/order_by_map.rs#L9-L22)：`pub struct OrderByMap(HashMap<String, OrderBy>)`、`copied()`、`unwrap_or_else(|| self.0.get("*").copied().unwrap_or_default())`。
- [`Default` 与手写 `Deserialize` 两条补键路径](/D:/opensource-repos/search/meilisearch/crates/milli/src/order_by_map.rs#L28-L60)：`map.insert("*".to_string(), OrderBy::Lexicographic)` 与 `entry("*".to_string()).or_insert(OrderBy::default())`。
- [`DisabledTyposTerms` 的读与写](/D:/opensource-repos/search/meilisearch/crates/milli/src/disabled_typos_terms.rs#L15-L38)：`remap_types::<Str, SerdeJson<DisabledTyposTerms>>()`、`.map(|option| option.unwrap_or_default())`、`put_disabled_typos_terms` 的两个 `?`。
- [`is_exact` 的 `all` 判据](/D:/opensource-repos/search/meilisearch/crates/milli/src/disabled_typos_terms.rs#L41-L46)：`disable_on_numbers && word.chars().all(|c| c.is_numeric() || c.is_ascii_punctuation())`。
- [`WordPosition` 的手写默认](/D:/opensource-repos/search/meilisearch/crates/milli/src/word_position_enabled.rs#L33-L37)：`impl Default for WordPosition { fn default() -> Self { Self { enabled: true } } }`。
- [`ForeignKey` 的两条注解与三个存取](/D:/opensource-repos/search/meilisearch/crates/milli/src/foreign_key.rs#L9-L36)：`#[routes::request(setting, no_error)]`、两个 `#[request(required)]`、`put_foreign_keys`/`delete_foreign_keys`/`foreign_keys`。
- [`FieldidsWeightsMap` 的四个操作](/D:/opensource-repos/search/meilisearch/crates/milli/src/fieldids_weights_map.rs#L13-L46)：`insert`/`remove` 返回旧值、`weight` 的 `copied()`、`ids()` 的 `keys().copied()`。
- [`from_field_id_map_without_searchable` 的过滤](/D:/opensource-repos/search/meilisearch/crates/milli/src/fieldids_weights_map.rs#L27-L36)：`filter(|(_fid, name)| !crate::is_faceted_by(name, RESERVED_VECTORS_FIELD_NAME))`、`map(|(fid, _name)| (fid, 0))`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/` 下 `order_by_map.rs`、`disabled_typos_terms.rs`、`word_position_enabled.rs`、`foreign_key.rs`、`fieldids_weights_map.rs`，本页所有符号的出处。
- [`HashMap::entry` 文档](https://doc.rust-lang.org/std/collections/struct.HashMap.html#method.entry)：本页只用它确认「`or_insert` 在键已存在时不动」这条语义。

## 与主核 / AI 的关系

这是「一组按字段配置的小表怎么给出默认值」的做法：排序表用「字段 → 星号 → 类型默认」三层；两张布尔表用同一个「读不到就用默认」；权重表用 `None` 与 `Some(0)` 区分「没配」与「零」。需要记住的三条边界是——`is_exact` 对空串为真、标点只认 ASCII、以及星号那条在两条构造路径里默认值可能不同。把最后一条忽略、在两条路径上得到不同行为，会是那种「新建的库与读回来的库表现不同」的怪 bug。
