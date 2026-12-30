---
project: meilisearch
feature: asc-desc-member-and-error-mapping
title: "Meilisearch 的 asc_desc.rs：Member 的字符串解析与 Display、AscDesc 用 rsplit_once(':') 拆方向、AscDescError 在搜索与设置两条通道上的映射"
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/asc_desc.rs
    symbols: [AscDescError, GeoError, InvalidSyntax, ReservedKeyword, CriterionError, BadGeoError, Lat, Member, AscDesc, Asc, Desc, Field, Geo, member, field, geo_point, is_asc, AscDesc::Asc, InvalidName, ReservedNameForSort, ReservedNameForFilter, ReservedName, SortError, ParseGeoError, into_search_error, into_document_error, UserError, SortError::InvalidName, SortError::BadGeoPointUsage, RESERVED_GEO_FIELD_NAME, ReservedNameForSettings, parse_asc_desc, rsplit_once, from_str, Display, from]
---

# Meilisearch 的 asc_desc.rs：一条排序规则从文本到两个错误通道

## 先讲个场景

搜索时带上 `sort: ["price:asc"]`，或者索引设置里写一条排序规则，服务端都要把「字段名 + 方向」这段文本拆成两样东西：**排哪个字段**与**往哪个方向**。有的字段名长得很像函数调用——`_geoPoint(48.8, 2.3)`——这种就不是普通字段，而是一对经纬度坐标。

Meilisearch 把这件事都放在一个文件里：`crates/milli/src/asc_desc.rs`。它用 `Member` 表示「排序的目标」，用 `AscDesc` 表示「目标加方向」，用两个错误枚举把解析失败往外送。**同一个解析错误在搜索路径与设置路径上要变成不同的消息**，这正是该文件里 `From<AscDescError>` 实现了两次的原因。

这个文件还有一层容易被忽略的设计：**解析错误有三种，而关于它们的文案不止三句**。AscDescError 的三个变体在搜索通道里最后落到 CriterionError 的五个变体上，在设置通道里落到 SortError 的六个变体上。写作者若只读 Display 的文案，会以为「保留词」只有一种；其实同样一句「这是一个保留词」，在两条路径上会被翻译成完全不同的东西。

对调用方而言，这决定了「用户看到的报错」取决于请求来自哪条路。搜索请求里写了 _geoPoint:asc 与更新索引设置里写了 _geoPoint:asc，返回的错误并不相同。本页先把两条路都画出来，再逐个说明它们的分叉点。

## 一句话职责

- `Member::from_str` 把一段文本分成「坐标」或「字段」两类；`AscDesc::from_str` 在它外面再剥掉末尾的 `:asc` 或 `:desc`。
- `AscDescError` 是解析阶段的错误，三个变体分别是 `GeoError`、`InvalidSyntax`、`ReservedKeyword`。
- 两种下游错误：`CriterionError`（搜索通道）与 `SortError`（设置与文档通道），由同一个 `AscDescError` 翻译而来，**档位并不一一对应**。

## 机制是什么

### 解析顺序：先看方向，再看目标

`AscDesc::from_str` 只做一件事：`text.rsplit_once(':')`。若右侧恰好是 `asc` 或 `desc`，左侧整段交给 `Member::from_str`；否则返回 `InvalidSyntax`，`name` 是整段原文。**方向必须写在最后一个冒号之后**，字段名本身带冒号仍然可用，测试里的 `a:b:desc` 就得到 `Desc(Field("a:b"))`。

### 目标解析：坐标优先，其次保留词

`Member::from_str` 先用 `strip_prefix("_geoPoint(")` 与 `strip_suffix(')')` 做两道剥壳；两道都成功才算候选坐标。候选内部用 `split_once(',')` 拆经纬度，再各自 `trim().parse()`；解析失败与缺少逗号都回 `ReservedKeyword { name }`——**注意此时 `name` 是剥壳后的内层文本**。解析成功后做范围检查：纬度必须落在 `[-90, 90]`、经度落在 `[-180, 180]`，否则分别抛 `BadGeoError::Lat` 或 `BadGeoError::Lng`。

不是坐标候选的文本走另一条路：先 `is_reserved_keyword(text)`，再逐个看是否以 `_geoRadius(`、`_geoBoundingBox(`、`_geo(`、`_geoDistance(` 开头；命中即 `ReservedKeyword`，否则成为 `Field(text)`。

### 显示与访问器

`Member` 的 `Display` 与解析互逆：`Field` 原样输出，`Geo` 输出 `"_geoPoint(lat, lng)"`，两位都用默认格式且逗号后有一个空格。访问器成对存在：`Member::field()` 与 `geo_point()` 各返回 `Option`，`AscDesc::field()` 转发给成员。图里展示了两个错误枚举以及两种翻译的对照。

<figure class="wiki-viz" data-viz="meilisearch-f57-asc-desc-member-and-error-mapping" data-kind="flow-chart" data-title="Meilisearch 的 asc_desc：成员解析、排序方向与两条错误通道"></figure>

## 数据结构长什么样

### `Member`：两个变体

```rust
pub enum Member {
    Field(String),
    Geo([f64; 2]),
}
```

坐标固定是长度二的数组，下标 `0` 是纬度、`1` 是经度。`Member` 派生了 `Debug`、`Serialize`、`Deserialize`、`Clone`、`PartialEq`——它可以来回序列化，这也解释了文件里测试用 `assert_eq!` 直接比较。`Field` 与 `Geo` 的访问器都是 `match` 的两个分支。

### `AscDesc`：再包一层方向

`AscDesc` 只有 `Asc(Member)` 与 `Desc(Member)` 两个变体，同样派生 `Serialize`、`Deserialize`。`member()` 返回内部引用，`is_asc()` 用 `matches!` 判 `Asc`，没有 `is_desc`。两个方向的语义只体现在这个枚举里，解析阶段不把方向写成 `bool`。

### 两个错误枚举的成员

`AscDescError` 三个变体都带 payload：`GeoError(BadGeoError)` 用 `#[error(transparent)]` 直通；另两个是 `InvalidSyntax { name }` 与 `ReservedKeyword { name }`。`SortError` 有六个变体：`ParseGeoError { error }`、`BadGeoPointUsage { name }`、`InvalidName { name }`、`ReservedName { name }`、`ReservedNameForSettings { name }`、`ReservedNameForFilter { name }`。`into_search_error` 与 `into_document_error` 都把 `SortError` 包成 `Error::UserError(UserError::SortError { error: self, search: true/false })`。

### 成员里存的是什么

Field(String) 里的字符串就是它被解析出来时的原样文本。因为 AscDesc::from_str 传给它的是 
split_once(':') 左侧的切片，字段名里的空格、括号、冒号都会被保留下来。测试里 `truc(12, 13):desc 被接受为 Field("truc(12, 13)")，说明「带括号」本身不是什么特殊语法，只有以 _geoPoint( 开头的文本才会被当作坐标候选。

Geo([f64; 2]) 里两个数的顺序与语义不能混：第一个是纬度（范围更窄），第二个是经度。解析时 split_once(',') 的是第一次出现的位置，因此 _geoPoint(35, 85, 75) 会被拆成「35」与「85, 75」两段，后者解析失败，结果不是「三个数」这样的专门错误，而是 ReservedKeyword。这一点比看起来重要：错误档位取决于**第一个逗号**后面能不能解析出单个浮点数，而不是取决于「一共给了几个数」。

### 枚举的派生与序列化

Member 与 AscDesc 都带 Serialize、Deserialize。这意味着一条排序规则可以原样穿过 JSON 边界：序列化出来的形状由派生代码决定，Field 对应一个对象形态，Geo 对应数组。这个性质让解析不成功也不会「变一半」——要么得到枚举值，要么拿到错误，没有中间状态残留。

两个错误枚举都只带 Debug 与 Error，没有序列化派生。AscDescError 另有一个 From<BadGeoError>，让范围检查失败可以直接用 ? 抛出；BadGeoError 本身来自 crate::search::facet，本页只用到它的 Lat 与 Lng 两个变体。

### 两条翻译对照里的工程取舍

把两张 match 摆在一起看，能看到三处刻意的不同。第一，搜索侧把越界坐标统一换成 _geoPoint 这个固定名字的 ReservedNameForSort，设置侧则保留原始 BadGeoError 对象，因为 SortError 的 ParseGeoError 就是为了承载它。第二，搜索侧对 _geoRadius、_geoBoundingBox 前缀只留下前缀本身，设置侧同样做了截断——两边都在「不把用户输入的整句塞进错误」这一点上选择了固定文案，唯独 BadGeoPointUsage 与 ReservedName 原样保留 
ame。第三，只有设置侧多了 ReservedNameForSettings 这一档，对应「名字恰好等于 _geo 字段名」的情况；搜索侧没有相等的判断，它只看前缀。

### 测试提供的事实

parse_asc_desc 断言每个无效输入的**具体变体**与错误文案。比如 _geoPoint:asc 期望的是 ReservedKeyword { name: "_geoPoint" } 而不是 InvalidSyntax；_geoPoint(90.000001, 0):asc 期望的是 GeoError(BadGeoError::Lat(90.000001))。测试还覆盖了 _geo(12, -2021):asc 与 _geoDistance(12, -2021):asc 这两条前缀路径，印证了「前缀命中优先级高于具体内容检查」的实现顺序。

## 怎么实现的

### 坐标的四个检查

坐标检查的**顺序**是固定的：`split_once(',')` → 两侧 `trim().parse()` → 纬度范围 → 经度范围。前两步失败都回 `ReservedKeyword`，所以 `_geoPoint(35, 85, 75):asc` 与 `_geoPoint(18):asc` 得到的是「保留词」而不是「非法地理坐标」；只有解析成数但越界的输入才得到 `GeoError`，例如 `_geoPoint(200, 200):asc` 给出 `Lat(200.)`，`_geoPoint(0, -180.000001):desc` 给出 `Lng(-180.000001)`。

### 两处「保留词」判定

`is_reserved_keyword(text)` 是一个可复用的判定，测试里 `_geoPoint:asc` 与 `_geoDistance:asc` 都因它返回 `ReservedKeyword`。另一处是上面四个前缀的简单判断，它们针对的是「像函数调用但没成功剥壳」的文本。两条检查都发生在「转成 `Field` 之前」，因此任何命中都不会被静默当成字段名。

### `Member` 的显示

`Display` 对 `Geo` 用 `write!(f, "_geoPoint({}, {})", lat, lng)`。这两个 `{}` 用的默认浮点格式，因此 `42.0` 会显示成 `42`——错误消息里出现的 `Lat(200.)` 与测试字面量 `200.` 也是同一套格式。读输出时不要依赖小数位数。

### 翻译到 `CriterionError`

```
GeoError(_)                      -> ReservedNameForSort { name: "_geoPoint" }
InvalidSyntax { name }           -> InvalidName { name }
ReservedKeyword，以 _geoPoint 开头 -> ReservedNameForSort { name: "_geoPoint" }
ReservedKeyword，以 _geoRadius 开头 -> ReservedNameForFilter { name: "_geoRadius" }
ReservedKeyword，以 _geoBoundingBox 开头 -> ReservedNameForFilter { name: "_geoBoundingBox" }
其余 ReservedKeyword              -> ReservedName { name }
```

**两条地理前缀都丢掉了原名字**，只保留 `_geoRadius` 与 `_geoBoundingBox` 这两个前缀本身，所以搜索侧的错误消息只会说「这个名字是保留词」，不会带上完整输入。

### 翻译到 `SortError`

```
GeoError(error)                            -> ParseGeoError { error }
InvalidSyntax { name }                     -> InvalidName { name }
ReservedKeyword，以 _geoPoint 开头        -> BadGeoPointUsage { name }
ReservedKeyword，等于 RESERVED_GEO_FIELD_NAME -> ReservedNameForSettings { name }
ReservedKeyword，以 _geoRadius 开头        -> ReservedNameForFilter { name: "_geoRadius" }
ReservedKeyword，以 _geoBoundingBox 开头   -> ReservedNameForFilter { name: "_geoBoundingBox" }
其余 ReservedKeyword                       -> ReservedName { name }
```

与搜索侧的差别有四处：地理越界保留原始 `BadGeoError` 而不是换成固定文案；`_geoPoint` 前缀换成了专门的 `BadGeoPointUsage`；恰好等于 `_geo` 字段名的名字走 `ReservedNameForSettings`；`ReservedKeyword` 的 `name` 没有做截断。

### 测试钉住的东西

`parse_asc_desc` 一张表里两头对照：有效输入包括多空格坐标、边界值 `_geoPoint(90.000000000, 180):desc`、带括号的普通字段名 `truc(12, 13):desc`；无效输入包括 `truc:deesc`、`truc:asc:deesc`、`_geoPoint(42.12 , 59.598)`（缺方向）、`_geoPoint(42,12 , 59,598):desc`（经纬度里成了四个数），以及 `_geoPoint(35, 85, 75):asc` 这类多逗号的写法。**测试是心理模型最直接的证据来源**，它对每个无效输入都断定了具体变体而非仅仅「报错」。

## 一次操作里数据怎么变

以 `_geoPoint(42, 59):asc` 为例：

1. `rsplit_once(':')` 把 `_geoPoint(42, 59)` 交出去，方向是 `asc`。
2. `Member::from_str` 剥掉 `_geoPoint(` 与 `)`，得到 `42, 59`。
3. `split_once(',')` 得到 `42` 与 ` 59`；`trim()` 后各自 `parse::<f64>()` 成功。
4. 纬度 `42` 在 `[-90, 90]` 内、经度 `59` 在 `[-180, 180]` 内，返回 `Member::Geo([42.0, 59.0])`。
5. 外层包成 `AscDesc::Asc(...)`，整串解析结束。

失败路径也走一遍：`_geoPoint(200, 200):asc` 到第 4 步时 `lat` 是 `200.0` 不在范围内，得到 `Err(AscDescError::GeoError(BadGeoError::Lat(200.0)))`。它若被转进搜索通道，变成 `CriterionError::ReservedNameForSort { name: "_geoPoint" }`；若被转进设置通道，变成 `SortError::ParseGeoError`，里面仍留着 `BadGeoError::Lat(200.0)`。

换成 `truc:deesc`：`rsplit_once(':')` 右侧是 `deesc`，不是 `asc` 或 `desc`，直接得到 `InvalidSyntax { name: "truc:deesc" }`。进入两条通道后分别成为 `CriterionError::InvalidName` 与 `SortError::InvalidName`，`name` 都是整串原文。

再走一条「语法错」的变化：解析 `truc:machin。
split_once(':') 得到左侧 `truc 与右侧 machin，右侧既不是 `asc` 也不是 desc，因此立即返回 InvalidSyntax { name: "truc:machin" }，Member::from_str 根本没被调用。这解释了为什么 `truc:asc:deesc 报的是语法错而不是「字段名非法」：方向段不合法，还轮不到去检查左侧。

还有一条值得单独看的序列：_geoPoint(42.12 , 59.598):deesc，它同样在方向这一步就被否掉；把它改成 :desc 才进入目标解析，而带空格的 42.12  因为 	rim() 之后仍能 parse 成浮点数，结果是合法的 Desc(Geo([42.12, 59.598]))。也就是说**方向错与坐标错发生在两个不同的阶段**，坐标里的空格与小数点都不是问题。

最后看整串 _geoPoint(200, 200):asc。方向拆出 `asc`，目标解析走到纬度范围判断时失败，得到 GeoError(BadGeoError::Lat(200.0))。这条错误若进入设置通道，SortError::ParseGeoError 带着的仍是 BadGeoError 本身；在测试里它被写成 GeoError(BadGeoError::Lat(200.))，因为断言比较的是枚举值而不是格式化文本。


再补充一个正常路径上的细节：AscDesc::field() 只是把 member().field() 转一手，对坐标返回 None，对字段返回 Some(&str)。调用方若想把排序规则序列化回文本，可以直接用 Display 格式化 Member，再接上方向——无论是 `asc` 还是 desc 都由枚举本身决定。需要留意的是 AscDesc 没有直接的 Display，只有 Member 有；方向那一半要怎么拼回字符串是调用侧的事。

失败路径的末尾也要交代清楚：into_search_error 与 into_document_error 都返回 Error，而不是直接抛。区别只有构造 UserError::SortError 时那个 search 字段是真还是假。因此同一份 SortError 值在不同调用点会变成不同的错误对象，上游若按错误类别分支，要按这个顺序去匹配。

## 关键取舍

- **方向用 `rsplit_once` 取最后一个冒号。** 字段名里带冒号仍能工作（测试的 `a:b:desc`）；代价是一定要把方向写在末尾，`_geoPoint(42.12 , 59.598)` 没有方向会被直接判为语法错。
- **坐标格式与普通字段用同一段文本判定。** 剥壳成功才算坐标；代价是 `_geoPoint(...)` 解析失败时只能回落到保留词档，而不像越界那样有专门的 `BadGeoError`。
- **同一个解析错误翻两次。** 搜索与设置有各自的用户错误形状；代价是两条翻译必须手工保持同步，图里就出现了同名前缀在不同通道的不同档位。
- **错误文案里保留原始 `name` 而不做重写。** `InvalidSyntax { name }` 与 `InvalidName` 都原样带整串输入；代价是消息长，但调用方能定位到具体输入。
- **`RESERVED_GEO_FIELD_NAME` 只在一个分支里被比对。** Sorting 侧对恰好等于 `_geo` 的输入给出专用的 `ReservedNameForSettings`，别的写法落回 `ReservedName`。

## 边界与常见误解

- **以为 `_geoPoint:asc` 是坐标：** 它是保留词，因为没有括号与逗号，直接落进 `is_reserved_keyword` 那条分支。
- **以为越界坐标报 `InvalidSyntax`：** 不是，越界得到 `GeoError(BadGeoError::Lat/Lng)`；拼不出两个数才走 `ReservedKeyword`。
- **以为错误消息里带小数位：** `{}` 的默认格式把 `200.0` 写成 `200`，所以测试里的 `Lat(200.)` 在源码插值里看到的是 `200`。
- **以为搜索与设置的错误码一致：** 同一个 `ReservedKeyword { name: "_geoPoint" }` 在搜索侧是 `ReservedNameForSort`、在设置侧是 `BadGeoPointUsage`。
- **以为 `a:b:desc` 字段名是两个冒号段：** 方向取最后一段，字段名就是 `a:b`。
- **以为坐标剥壳失败还能保留为普通字段：** 只要以 `_geoPoint(` 开头且以 `)` 结尾，进到坐标分支后失败一律报 `ReservedKeyword`，不会再当字段名。

- **以为同一句文案对应同一个变体：** 两个枚举里都有「保留词」一类，但它们的档位名字与是否保留原始 
ame 都不一样，例如 ReservedNameForFilter 在搜索侧固定放前缀、在设置侧同样截断，而 ReservedName 两边都保留。
- **以为 AscDesc 能直接格式化成文本：** 只有 Member 实现了 Display，方向部分要调用方自己接。
- **以为 _geoPoint(...) 坐标解析是「尽量解释」：** 剥壳成功后只有两条路：能解析成数并落在范围内，或者报错；不存在退回去当字段名的分支。
- **以为错误里的 `200.` 是笔误：** 它是测试源码里 `200.` 这个字面量的写法，解析出来的数值是 `200.0`；`Display` 对整数值的浮点默认打印成 `200`，读测试时按数值语义理解即可。
- **以为 is_reserved_keyword 与四个前缀检查分开执行会有次序问题：** 二者在同一个 if 条件里用 || 连接，任一命中即返回保留词；前缀检查只决定「结果是不是保留词」，不改变档位。

## 源码落点

- [`Member` 的解析与显示](</D:/opensource-repos/search/meilisearch/crates/milli/src/asc_desc.rs#L54-L115>)：`Field` 与 `Geo` 两种目标、经纬度范围检查、`Display`。
- [`AscDesc` 的方向拆分](</D:/opensource-repos/search/meilisearch/crates/milli/src/asc_desc.rs#L122-L154>)：`rsplit_once(':')` 与 `InvalidSyntax`。
- [`SortError`](</D:/opensource-repos/search/meilisearch/crates/milli/src/asc_desc.rs#L157-L173>)：六个变体与两个 `into_*_error` 方法。
- [翻译到 `SortError`](</D:/opensource-repos/search/meilisearch/crates/milli/src/asc_desc.rs#L185-L204>)：与 `RESERVED_GEO_FIELD_NAME` 的比对。
- [翻译到 `CriterionError`](</D:/opensource-repos/search/meilisearch/crates/milli/src/asc_desc.rs#L32-L50>)：`GeoError` 换成固定文案的那几支。
- [测试 `parse_asc_desc`](</D:/opensource-repos/search/meilisearch/crates/milli/src/asc_desc.rs#L208-L300>)：有效与无效输入的变体断言。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/asc_desc.rs`，本页全部符号的出处。
- [Meilisearch 官方文档](https://www.meilisearch.com/docs)：本页只用它说明这个项目本身，没有用它作行为断言。

## 与主核 / AI 的关系

这一页是 Meilisearch 的 `asc_desc.rs`：一个字段名与两维坐标的 `Member`、一个只会把方向拆出来的 `AscDesc`、一个三变体的 `AscDescError` 翻译到两种六变体错误。需要记住四条边界——**方向取最后一个冒号**、**越界坐标与「解析不出两个数」走不同的错误档**、**两条通道对同一个名字给出不同档位**、**地理类前缀在错误消息里会被截掉**。
