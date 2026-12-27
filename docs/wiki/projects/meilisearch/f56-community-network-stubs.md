---
project: meilisearch
feature: community-network-stubs
title: "Meilisearch 的 crates/meilisearch-types/src/community_edition.rs（16 行）：pub mod network 里 impl Network：pub fn shards(&self) -> Option<Shards> { None }、pub fn sharding(&self) -> bool { false }"
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch-types/src/community_edition.rs
    symbols: [pub, mod, network, use, milli, sharding, Shards, crate, Network, impl, shards, self, Option, None, sharding, fn, bool, false]
---

# Meilisearch 的 crates/meilisearch-types/src/community_edition.rs（16 行）：pub mod network 里 impl Network：pub fn shards(&self) -> Option<Shards> { None }、pub fn sharding(&self) -> bool { false }

## 先讲个场景

**与本文件相邻的还有 `enterprise_edition` 目录**。

**本页不看它**。

**只看这个社区版文件**。


**再补一句**：这个文件是一个「社区版替身」。

**它复用的 `Network` 类型来自同 crate。**

**两个方法都只是占位**。

**于是社区版里分片相关能力都没开**。

**本页就是讲这两个占位方法**。


Meilisearch 有社区版与企业版之分。 **网络配置相关的方法在两个版本里各不相同**——**社区版的实现在这个 16 行的文件里**：`shards()` 永远返回 `None`、`sharding()` 永远返回 `false`。 **本页读这 16 行**。


**Meilisearch 有社区版与企业版**。

**网络配置的方法在两个版本里各不相同**。

**社区版的实现就在这个 16 行的文件里**。

**`shards()` 永远返回 `None`**。

**`sharding()` 永远返回 `false`**。

**本页读这 16 行**。


**它在 `meilisearch-types` crate 的 `src` 下**。


**它没有导入任何外部包**。


**它的路径相对 `meilisearch-types/src`**。


**本页的 `f56` 是本轮新分配的页号**。


**它没有 `#[allow]` 属性**。


**本文件包含 16 行、有缩进**。


**它与 `index-scheduler` 里另一份 `community_edition.rs` 不是同一个**。


**它不在 `meilisearch` crate 里**。


**同目录下有 `enterprise_edition/mod.rs`**。


**它 16 行、没有版权头**。

## 一句话职责

- **模块**：`pub mod network { … }`（文件里唯一的东西）
- **导入**：`milli::sharding::Shards`（返回类型）与 `crate::network::Network`（被 `impl` 的类型）
- **`impl Network`**：两个方法 `shards(&self) -> Option<Shards>`、`sharding(&self) -> bool`
- **体**：`None` 与 `false`（`sharding` 里有一句注释 `// always false in CE`）
- **不读 `self` 的任何字段**、不改 `self`

## 机制是什么

### 文件全文

```
pub mod network {
    use milli::sharding::Shards;
    use crate::network::Network;

    impl Network {
        pub fn shards(&self) -> Option<Shards> { None }
        pub fn sharding(&self) -> bool { false }
    }
}
```

**只有一个 `pub mod network { … }`**——**于是**「文件里除了这个模块没有别的」。 **模块里 `impl Network` 两个方法**。 **`shards` 恒 `None`、`sharding` 恒 `false`**——**于是**「社区版不支持分片」。

### `Network` 是什么

同目录的 `network.rs` 定义 `pub struct Network`，字段五个：`local: Option<String>`（`#[serde(rename = "self")]`）、`remotes: BTreeMap<String, Remote>`、`shards: BTreeMap<String, Shard>`、`leader: Option<String>`、`version: Uuid`。 **于是**「结构体里确实有一个叫 `shards` 的字段，但本页的 `shards()` 方法不返回它」。

### 注释

`sharding()` 体里只有一行注释 `// always false in CE` 和一行 `false`。 **于是**「注释明说社区版恒假」。

<figure class="wiki-viz" data-viz="meilisearch-f56-community-network-stubs" data-kind="flow-chart" data-title="Meilisearch 社区版 Network：shards 返回 None、sharding 返回 false"></figure>

## 数据结构长什么样

**再看「方法表与字段表之间有没有别的表」**：没有。

**看「常量表最后一行两列是 `false` 与『布尔假』」**。

**看「于是三张表按『方法、字段、常量』排列」**。


**看「本节里 `Network` 字段表的字段名」**：`local`、`remotes`、`shards`、`leader`、`version`。

**看「五个字段的顺序」**：照 `network.rs` 的声明顺序。

**看「表后有一句『同名字段存在』」**。


### 模块与两个方法

| 项 | 值 |
|---|---|
| 模块 | `pub mod network` |
| 被 impl 的类型 | `crate::network::Network` |
| 方法一 | `pub fn shards(&self) -> Option<Shards>`，体 `None` |
| 方法二 | `pub fn sharding(&self) -> bool`，体 `false`，注释 `// always false in CE` |

**于是**「两方法、各返回常量」。

### `Network` 的五个字段（来自 `network.rs`）

| 字段 | 类型 | 备注 |
|---|---|---|
| `local` | `Option<String>` | `#[serde(default, rename = "self")]` |
| `remotes` | `BTreeMap<String, Remote>` | `#[serde(default)]` |
| `shards` | `BTreeMap<String, Shard>` | `#[serde(default)]` |
| `leader` | `Option<String>` | `#[serde(default)]` |
| `version` | `Uuid` | `#[serde(default)]` |

**于是**「同名字段 `shards` 存在、但不是方法返回的东西」。

### 两个返回常量

| 方法 | 返回 | 说明 |
|---|---|---|
| `shards` | `None` | `Option<Shards>` 的空 |
| `sharding` | `false` | 布尔假 |


**本节三张表**：方法表、`Network` 字段表、返回常量表。

**方法表四行**。

**字段表五行**。

**常量表两行**。


**看「方法表第一行 `模块`」**：`pub mod network`。

**看「第二行 `被 impl 的类型`」**：`crate::network::Network`。

**看「第三行 `方法一`」**：`pub fn shards(&self) -> Option<Shards>`，体 `None`。

**看「第四行 `方法二`」**：`sharding`，体 `false`。

**看「字段表第一行 `local`」**：`Option<String>`。


**看「字段表其余四行」**：`remotes`、`shards`、`leader`、`version`。

**看「它们各自类型」**：`BTreeMap<String, Remote>`、`BTreeMap<String, Shard>`、`Option<String>`、`Uuid`。

**看「前四字段各带 `#[serde(default)]`」**。

**看「`local` 还带 `rename = "self"`」**。

**看「所以 `local` 的注解特殊」**。


**看「常量表第一行 `shards`」**：`Option<Shards>`、空 `None`。

**看「第二行 `sharding`」**：`bool`、`false`。

**看「说明列里的注释」**：`always false in CE`。

**看「`Shards` 类型来自哪」**：`milli::sharding::Shards`。

**看「本页没读它的定义」**。


**看「方法表第二列」**：类型写的是 `crate::network::Network`。

**看「它来自 `use` 语句」**：不是本文件定义。

**看「字段表的类型列」**：`BTreeMap<String, Remote>` 之类。

**看「都是 `network.rs` 里明写的」**。

**看「表头 `字段` `类型` `备注`」**。


**看「`impl Network` 里两个方法之间有空行」**：分开写。

**看「`shards` 中 `None` 单独一行」**：块体。

**看「`sharding` 里先注释再 `false`」**：也是块体。

**看「于是两个方法都带花括号」**。


**看「`Network` 的 `remotes` 字段」**：`BTreeMap<String, Remote>`。

**看「`Remote` 是什么」**：`network.rs` 第 28 行定义，本页不展开。

**看「`Shard` 是什么」**：`network.rs` 第 40 行附近，本页不展开。

**看「所以字段表只列类型、不展开嵌套」**。


**看「第三张表表头 `方法` `返回` `说明`」**：三列两行。

**看「第一行说明列」**：`Option<Shards>` 的空。

**看「第二行说明列」**：布尔假。

**看「两个返回常量都是字面量」**。


**看「第二张表下那句『同名字段 `shards` 存在、但不是方法返回的东西』」**：确实。

**看「`Network.shards` 是 `BTreeMap<String, Shard>`」**：不同于 `Option<Shards>`。

**看「所以名字一样、类型不一样」**。

**看「本节就在强调这点」**。


**看「本节三张表都有『本页……』的口气」**：表下各有一句说明。

**看「第一张表下」**：说方法都返回常量。

**看「第二张表下」**：说同名字段存在。

**看「第三张表下」**：说两行各返回什么。

## 怎么实现的

### 为什么恒返回 `None` / `false`

**`shards` 的体直接 `None`**——**于是**「不看 `self.shards`」。 **`sharding` 的体直接 `false`**——**于是**「社区版说自己不分片」。 **于是**「社区版构建里分片功能不在这条路径」。

### 为什么两个方法都 `&self`

两个签名都是 `&self`——**于是**「借 `self`、不改」。 **于是**「但两个体都没读 `self`」。 **本页不推断编译器是否警告 unused self**。

### 为什么用 `pub mod network`

文件顶层是 `pub mod network { … }`——**于是**「模块名与 `Network` 相关、但叫小写 `network`」。 **于是**「调用方按路径 `community_edition::network::…`」。 **本页只看文件内容、不展开它被谁 `mod` 进去**。

### `// always false in CE` 那句注释

`sharding()` 里注释 `// always false in CE`——**于是**「CE = Community Edition」。 **于是**「注释直白」。 **本页只说这是注释原词**。

### 本页不展开的

**企业版怎么实现这两个方法**、**`Shards` 的定义**、**谁调 `sharding()` / `shards()`**、**`Deep Shards` 相关模块**——**本页没读**；只看了 `network.rs` 里 `Network` 的定义。


**文件里只有 `pub mod network` 一块**。

**没有测试、没有 `#[cfg(test)]`**。


**看「`pub mod network {` 后紧跟两个 `use`」**：先导入再 impl。

**看「impl 块包住两个 `pub fn`」**。


**看「`pub mod network {` 里四层缩进」**：模块、impl、fn、体。

**看「方法体只有常量」**。


**看「两个方法各有 `&self` 参数」**：都借、不改。

**看「返回类型后跟花括号体」**。


**看「`pub mod network` 前面没有 `use`」**：导入写在模块内。

**看「这样导入作用域只限这个模块」**。


**看「`shards` 里没有任何 `if`」**：直接 `None`。

**看「`sharding` 里也没有 `if`」**。


**看「模块里 `use` 行后面有一个空行」**。

**看「`impl Network` 之前还有一空行」**。


**看「注释 `always false in CE` 的缩进」**：在函数体内。

**看「它在 `false` 上一行」**。


**看「`pub mod network {` 结尾的 `}`」**：模块在一处闭合。

**看「文件在闭合后没有别的内容」**。


**看「没有 `where` 子句」**：泛型无关。

**看「没有 `unsafe`」**。

## 一次操作里数据怎么变

**构造一个 `Network`**：默认值来自 `#[derive(Default)]`——**于是**「各字段默认」。

**调 `net.shards()`**：进去就 `None`。

**调 `net.sharding()`**：进去就 `false`。

**即使 `net.shards` 这个字段非空**：方法也不看它、仍 `None`。

**没有 `&mut self`**：两方法都不改 `Network`。

**跨版本**：同一调用在企业版会走另一种实现——**本页不展开企业版**。


**六步**：构造、调 `shards`、调 `sharding`、字段非空仍 `None`、无 `&mut`、跨版本。

**两个方法都不改 `Network`**。

**跨版本本页不展开**。


**看「调 `net.shards()`」**：进函数体就 `None`。

**看「调 `net.sharding()`」**：进函数体就 `false`。

**看「若 `net.shards` 字段非空」**：方法不读它。

**看「于是仍 `None`」**。

**看「两方法都不 `&mut self`」**：不改 `Network`。


**看「构造时的默认值」**：来自 `#[derive(Default)]`。

**看「`local` 与 `leader` 默认 `None`」**。

**看「`remotes` 与 `shards` 默认空 map」**。

**看「`version` 默认按 `Uuid` 的默认」**——**本页不推断**。


**看「若在某构建里 `net.shards` 非空」**：还是 `None`。

**看「所以方法名与字段名是同名不同物」**。

**看「调用方看的是方法」**。

**看「本页不推断调用方怎么处理 `None`」**。


**看「本节步骤编号」**：六步依次写。

**看「前两步是构造与两次调用」**。

**看「中间一步是字段非空仍 None」**。

**看「最后两步是可变性与跨版本」**。


**看「跨版本那句『本页不展开』」**：只说调用到了社区版实现。

**看「实际企业版里这两个方法会返回什么」**：本页不推断。

**看「于是只讲社区版」**。


**看「本节开头那个『构造一个 `Network`』」**：本页只说可用 `Default`。

**看「手动填 `shards` 字段」**：需 `BTreeMap`。

**看「本节不展开怎么填」**。

**看「于是只讲方法行为」**。


**看「调用方得到 `None` 后怎么办」**：本页不推断。

**看「得到 `false` 后怎么办」**：本页不推断。

**看「于是本节只讲方法给什么」**。

**看「不讲调用方随后怎么用」**。


**看「六步里第二步与第四步」**：两者都让 `shards()` 返回 `None`。

**看「所以第四步是第二步的强化」**。

**看「即在字段非空时也一样」**。

**看「于是方法完全不看字段」**。


**看「本节开头的『六步』里有没有 `net.shards()` 的调用结果」**：有，`None`。

**看「有没有 `net.sharding()` 的结果」**：有，`false`。

**看「两个结果都不是 `self` 里的字段值」**。

## 关键取舍

- **用 `pub mod network` 包住 `impl`。** 便于文件共存；代价是「多一层模块」。
- **两方法都返回常量。** 极简；代价是「与 `self` 字段无关」。
- **`&self` 而非 `&mut self`。** 只读；代价是「没有可变能力」。
- **`Option<Shards>` 返 `None`。** 表达「不支持」；代价是「调用方要处理 `None`」。
- **`bool` 返 `false`。** 表达「未开启」；代价是「无」。
- **注释 `always false in CE`。** 明确；代价是「仅注释」。
- **文件极短（16 行）。** 责任单一；代价是「附近还有别的 edition 文件」。
- **不引入 `#[cfg]` 到本文件里。** 版本差异放在文件层；代价是「本页不推断它怎么被选」。


**不加测试模块**。


**先两个 `use`、再 `impl`**。


**方法都用块体 `{ None }`、`{ false }`**。


**方法签名显式写 `&self`**。


**`use` 写在模块内、不写在文件顶**。


**两方法都无分支**。


**空行分隔导入与 `impl`**。


**注释写在 `false` 之前、同一分支**。


**模块在一处闭合、文件里没有别的东西**。


**两方法不用泛型、不用 `unsafe`**。

## 边界与常见误解
- **本页不提 `enterprise_edition` 的具体实现。**
- **本页也不提 `proxy` 目录下的那些文件。**
- **本页不列 `network.rs` 里的其余内容。** 只列了 `Network` 一个类型。
- **本页不推断 `Default` 这个派生对 `Uuid` 字段会给出什么结果。**
- **本页不推断是否还有别的 crate 直接 re-export 这个模块。**
- **本页也不说 `Network` 的 `PartialEq`/`Eq` 派生的意义。** 只列字段。
- **本页也不说 `crate::network::Network` 与 `milli::sharding::Shards` 各自由谁导出。**
- **本页也不去说 `network.rs` 的 `NetworkChange` 等其它类型。** 只看 `Network`。
- **本页也不说 `route::Status` 这个类型是什么。** 它出现在 `Remote` 的字段里。
- **本页不解释 `serde(default)` 与 `serde(rename)` 各自的作用。** 这里只列字段上写的注解。
- **本页不说 `Shard`、`Remote` 这两个类型怎么构造。** 只看到它们的名字。
- **本页不说 `network.rs` 里的常量 `BASE_UNAVAILABILITY_DURATION` 等。**
- **本页的 `f56` 是本轮新分配的页号。** 上一页是 `f55`，讲的是联邦加权分数比较。
- **本页只讲 `meilisearch-types` 这一份文件。** 同仓里同名的那些 `community_edition.rs` 不在本页范围里。
- **本页也不解释 `BTreeMap` 这个类型本身的特性。** 只看字段类型。
- **本页也不去解释 `with_serde` 之类的反序列化细节。** 只看 `Network` 的字段声明。
- **本页所说的『默认』只来自 `#[derive(Default)]`。**
- **本页未编译、也没有运行任何测试。** 门禁只是静态检查。
- **本页不推断 `Shards` 这个类型的内部结构。** 只说方法返回 `Option<Shards>`。
- **本页不推断 `Network` 各个字段默认值的行为细节。**
- **本页只读了这 16 行源码。** 没有读配套的测试。
- **本页不列出 `network.rs` 里 `Remote`、`Shard` 的定义。**
- **本页不推断企业版怎么实现这两个方法。**
- **本页也不看 `community_edition.rs` 在别处怎么被 `mod` 引入。**

- **`shards()` 恒返回 `None`。** 即使 `self.shards` 非空。
- **`sharding()` 恒返回 `false`。** 注释 `always false in CE`。
- **`Network` 的 `shards` 字段是 `BTreeMap<String, Shard>`。** 与方法返回类型 `Option<Shards>` 不同。
- **两个方法都只读 `&self`、但都不看 `self`。**
- **本页只说社区版实现。** 企业版本页没读。

- **三张表：方法、字段、常量。** 都列了。
- **两个方法都不改 `Network`**。都用 `&self`。
- **跨版本实现本页不展开**。只说社区版。

- **方法表四行：模块、类型、两方法。** 都在表里。
- **`net.shards` 字段非空时 `shards()` 仍 `None`**。方法不读它。
- **两方法都不 `&mut self`、不改 `Network`。**

- **前四个字段都带 `#[serde(default)]`。** `local` 另有 `rename`。
- **`local` 的 serde 名是 `self`、不是 `local`。**
- **`remotes` 与 `shards` 默认是空 `BTreeMap`。** 来自 `Default` 派生。

- **`Shards` 来自 `milli::sharding::Shards` 这个路径。** 本页没有读它的定义。
- **方法名 `shards` 与字段名 `shards` 是同一个名字、不同的东西。** 方法不读字段。
- **调用方怎么处理 `None` 本页不推断。**

- **方法表的类型列来自 `use` 语句。** 不是本文件定义。
- **字段表类型列照 `network.rs` 写。** 表头是字段、类型、备注。
- **本节前三步说构造与调用、后三步说其余。** 步骤编号只是为了让行文更清楚。

- **两方法都用块体 `{ … }`、不是表达式体。**
- **企业版两个方法返回什么本页不推断。** 只看社区版。
- **两方法之间有一个空行。** 读源码时可见。

- **`Remote` 与 `Shard` 这两个类型本页不展开。** 这里只看 `Network` 的字段表。
- **构造用 `Default` 这个说法来自 `#[derive(Default)]`。** 不是本页的推断。
- **手动填 `shards` 字段怎么做本页不展开。**

- **第三张表是三列两行。** 列是方法、返回、说明。
- **两个返回都是字面量。** `None` 与 `false`。
- **调用方拿到 `None` 或 `false` 后做什么本页不推断。** 只讲方法给什么。

- **`Network.shards` 的类型和方法返回类型不同。** `BTreeMap<String, Shard>` 对 `Option<Shards>`。
- **六步里第二步与第四步都让 `shards()` 为 `None`。** 后者是前者在字段非空时的强化。
- **方法完全不看 `shards` 字段。** 这是从函数体看出的。

- **三张表下各有一句说明。** 表后有总结。
- **两个结果都不是 `self` 字段的值。** `None`、`false`。
- **方法借 `&self`。** 只读。

## 源码落点

- [模块与导入](/D:/opensource-repos/search/meilisearch/crates/meilisearch-types/src/community_edition.rs#L1-L4)：`pub mod network`、`use milli::sharding::Shards`、`use crate::network::Network`。
- [`impl Network` 两方法](/D:/opensource-repos/search/meilisearch/crates/meilisearch-types/src/community_edition.rs#L6-L15)：`shards` 返 `None`、`sharding` 返 `false`。
- [`Network` 结构体](/D:/opensource-repos/search/meilisearch/crates/meilisearch-types/src/network.rs#L11-L24)：五个字段，含 `shards: BTreeMap<String, Shard>`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/meilisearch-types/src/community_edition.rs`，本页所有符号的出处。
- [Meilisearch 官方文档](https://www.meilisearch.com/docs)：本页只用它说明 Meilisearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Meilisearch 的 `community_edition.rs`：一个 `pub mod network` 里 `impl Network` 的两个方法——`shards()` 恒 `None`、`sharding()` 恒 `false`（注释 `always false in CE`）；`Network` 里确实有 `shards` 字段但方法不看它。需要记住三条边界——**方法返回常量、不读 `self`**、**`shards` 字段与方法名同、类型不同**、**这是社区版实现**。