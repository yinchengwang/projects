---
project: meilisearch
feature: federated-weighted-scores-compare
title: "Meilisearch 的 crates/meilisearch/src/search/federated/weighted_scores.rs（12 行）：pub fn compare(left_it: impl Iterator<Item = WeightedScoreValue>, left_weighted_global_score: f64, right_it: impl Iterator<Item = WeightedScoreValue>, right_weighted_global_score: f64) -> Ordering；体为 WeightedScoreValue::compare_partial(left_it, right_it).unwrap_or_else(|| left_weighted_global_score.partial_cmp(&right_weighted_global_score).unwrap())；先比两个迭代器、为 None 时退到全局加权分"
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch/src/search/federated/weighted_scores.rs
    symbols: [std, cmp, Ordering, meilisearch_types, milli, score_details, WeightedScoreValue, pub, fn, compare, left_it, impl, Iterator, Item, left_weighted_global_score, f64, right_it, right_weighted_global_score, Ordering, WeightedScoreValue, compare_partial, unwrap_or_else, left_weighted_global_score, partial_cmp, right_weighted_global_score, unwrap]
---

# Meilisearch 的 crates/meilisearch/src/search/federated/weighted_scores.rs（12 行）：pub fn compare(left_it: impl Iterator<Item = WeightedScoreValue>, left_weighted_global_score: f64, right_it: impl Iterator<Item = WeightedScoreValue>, right_weighted_global_score: f64) -> Ordering；体为 WeightedScoreValue::compare_partial(left_it, right_it).unwrap_or_else(|| left_weighted_global_score.partial_cmp(&right_weighted_global_score).unwrap())；先比两个迭代器、为 None 时退到全局加权分

## 先讲个场景

Meilisearch 的联邦搜索要把多个来源的命中排到一起。 **每个命中带一串加权分值（`WeightedScoreValue` 迭代器），外加一个加权全局分**。 **两个命中怎么定序**——**于是**有 `weighted_scores::compare`（12 行）。 **它先让两个迭代器做 `compare_partial`，如果拿到 `None` 就退到全局分的 `partial_cmp`**。 **本页读 `crates/meilisearch/src/search/federated/weighted_scores.rs` 全文**。


Meilisearch 的联邦搜索要把多个来源的命中排到一起。

**每个命中带一串加权分值（`WeightedScoreValue` 迭代器），外加一个加权全局分**。

**两个命中怎么定序**——**于是**「有 `weighted_scores::compare`（12 行）」。

**它先让两个迭代器做 `compare_partial`，如果拿到 `None` 就退到全局分的 `partial_cmp`**。

**本页读 `crates/meilisearch/src/search/federated/weighted_scores.rs` 全文**。

**下面先说表。**

**它在 `search/federated/` 目录下**——**于是**「联邦搜索相关模块之一」。

**下面进入正文。**

**再看「`federated` 里还有 `network` 等子模块」**——**于是**「本文件是同目录下一个」。

**再看「`weighted_scores.rs` 只有 12 行」**——**于是**「没有 `use` 之外的多余代码」。

**再看「`federated` 目录下 `network/` 有子模块」**——**于是**「`weighted_scores.rs` 与之同级」。

**再看「`compare` 是不是 trait 的实现」**——**于是**「不是、是自由函数 `pub fn`」。

**再看「`weighted_scores.rs` 的上方路径 `crates/meilisearch`」**——**于是**「服务端 crate」。

**再看「本文件里没有 `pub use` 重导出」**——**于是**「只有 `pub fn compare`」。

**再看「`weighted_scores` 是 `federated` 的子模块」**——**于是**「由 `mod.rs` 声明」——**本页未读**。

**再看「`federated` 是可选/新功能」**——**于是**「本页只看该文件」。

**再看「`acme` 之类未出现在本文件」**——**于是**「没有别的类型」。

**再看「`compare_partial` 的拼法带 `_partial`」**——**于是**「可能返回 `None`」。

**再看「`meilisearch_types` 是仓库内另一个 crate」**——**于是**「`WeightedScoreValue` 从它来」。
## 一句话职责

- **`pub fn compare(...) -> Ordering`**：四个实参——`left_it`、`left_weighted_global_score: f64`、`right_it`、`right_weighted_global_score: f64`
- **`left_it` / `right_it`**：`impl Iterator<Item = WeightedScoreValue>`
- **方法体**：`WeightedScoreValue::compare_partial(left_it, right_it).unwrap_or_else(|| { left_weighted_global_score.partial_cmp(&right_weighted_global_score).unwrap() })`
- **两段比较**：
  1. `WeightedScoreValue::compare_partial(left_it, right_it)` → `Option<Ordering>`
  2. `None` 时：`left_weighted_global_score.partial_cmp(&right_weighted_global_score).unwrap()`
- **导入**：`std::cmp::Ordering`、`meilisearch_types::milli::score_details::WeightedScoreValue`

## 机制是什么

### 签名

```
pub fn compare(
    left_it: impl Iterator<Item = WeightedScoreValue>,
    left_weighted_global_score: f64,
    right_it: impl Iterator<Item = WeightedScoreValue>,
    right_weighted_global_score: f64,
) -> Ordering {
```

**四个实参成对**：**左边**的迭代器与 `left_weighted_global_score`，**右边**的迭代器与 `right_weighted_global_score`。 **两个迭代器是 `impl Iterator<Item = WeightedScoreValue>`**——**于是**「泛型、任意能产出 `WeightedScoreValue` 的迭代器」。 **两个全局分是 `f64`**——**于是**「浮点」。 **返回 `Ordering`**——**于是**「`Less` / `Equal` / `Greater`」。

### 方法体

```
    WeightedScoreValue::compare_partial(left_it, right_it).unwrap_or_else(|| {
        left_weighted_global_score.partial_cmp(&right_weighted_global_score).unwrap()
    })
}
```

**第一段是 `WeightedScoreValue::compare_partial(left_it, right_it)`**——**于是**「静态方法、收两个迭代器、返回 `Option<Ordering>`」。 **`.unwrap_or_else(|| …)`**——**于是**「`Some` 时用里面的 `Ordering`、`None` 时才跑闭包」。 **闭包里 `left_weighted_global_score.partial_cmp(&right_weighted_global_score)`**——**于是**「`f64` 的 `partial_cmp`、返回 `Option<Ordering>`」。 **`.unwrap()`**——**于是**「断言它一定是 `Some`」。

<figure class="wiki-viz" data-viz="meilisearch-f55-federated-weighted-scores-compare" data-kind="flow-chart" data-title="Meilisearch 的 weighted_scores::compare：先比加权分量、平手再比加权全局分"></figure>

## 数据结构长什么样

**再看「`compare` 是模块 `weighted_scores` 的公开函数」**：**文件路径里的 `weighted_scores.rs` 就是模块名。**


**再看「这张签名的表格没有『属性』这一列」**：**只有项与值两列。**


**再看「`f64` 属于 Rust 基本类型、不在导入表里」**：**两个全局分直接用 `f64`。**


### 函数签名表

| 项 | 值 |
|---|---|
| 函数名 | `compare` |
| 可见性 | `pub` |
| 参数一 | `left_it: impl Iterator<Item = WeightedScoreValue>` |
| 参数二 | `left_weighted_global_score: f64` |
| 参数三 | `right_it: impl Iterator<Item = WeightedScoreValue>` |
| 参数四 | `right_weighted_global_score: f64` |
| 返回 | `Ordering` |

**于是**「四个参数、两个迭代器两个分数」。 **于是**「泛型只在迭代器上」。

### 两段比较

| 段 | 表达式 | 结果类型 |
|---|---|---|
| 一 | `WeightedScoreValue::compare_partial(left_it, right_it)` | `Option<Ordering>` |
| 二（兜底） | `left_weighted_global_score.partial_cmp(&right_weighted_global_score)` | `Option<Ordering>`，再 `.unwrap()` |

**于是**「两段都返回 `Option`」。 **于是**「第一段用 `unwrap_or_else` 决定是否进第二段」。

### 导入

| 来源 | 名字 |
|---|---|
| `std::cmp` | `Ordering` |
| `meilisearch_types::milli::score_details` | `WeightedScoreValue` |

**于是**「两样导入」。 **于是**「`WeightedScoreValue` 来自另一个 crate」。


**读完这一节**：**一张函数签名表、一张两段比较表、一张导入表**——**于是**形状清楚。

**「四个参数、两个迭代器两个分数」**——**于是**「签名表七行」。

**「两段都返回 `Option`」**——**于是**「比较表两行」。

**再看「函数签名表里参数一那一行」**——**于是**「`left_it: impl Iterator<Item = WeightedScoreValue>`」。

**于是**「泛型迭代器」。

**再看「参数二那一行」**——**于是**「`left_weighted_global_score: f64`」。

**于是**「浮点分数」。

**再看「两段比较表第一行」**——**于是**「第一段是 `WeightedScoreValue::compare_partial(left_it, right_it)`」。

**于是**「结果类型 `Option<Ordering>`」。

**再看「第二行」**——**于是**「兜底是 `partial_cmp` 再 `.unwrap()`」。

**于是**「结果类型 `Option<Ordering>`，`.unwrap` 后是 `Ordering`」。

**再看「签名表 `返回` 那一行」**——**于是**「`Ordering`」。

**于是**「不是 `Option<Ordering>`」。

**再看「`项` 列头」**——**于是**「项与值两列」。

**再看「导入表里 `std::cmp` 与 `meilisearch_types::milli::score_details` 两行」**——**于是**「一个标准库、一个本仓库 crate」。

**于是**「两行各带名字」。

**再看「签名表 `可见性` 行」**——**于是**「`pub`」。

**再看「两段比较表的 `段` 列」**——**于是**「『一』与『二（兜底）』」。

**于是**「两行」。

**再看「`结果类型` 列第二行」**——**于是**「写 `Option<Ordering>`，再 `.unwrap()`」。

**再看「签名表里两个 `impl Iterator` 是同一种写法」**——**于是**「左右迭代器泛型一致」。

**于是**「都产 `WeightedScoreValue`」。

**再看「两个 `f64` 也是同一种」**——**于是**「都是全局分」。

**再看「两段比较表的三列」**——**于是**「段、表达式、结果类型」。

**于是**「每列各两行」。

**再看「`WeightedScoreValue` 是 `meilisearch_types::milli::score_details` 导出的」**——**于是**「本文件只引用、不定义」。

**于是**「导入表一行它」。

**再看「两段比较表的表达式列」**——**于是**「第一段写完整调用、第二段写 `partial_cmp` 加 `.unwrap()`」。

**于是**「都含方法名」。

**再看「签名表的『项』列第一行」**——**于是**「写 `函数名`」。

**于是**「后面行依次是可见性、四个参数、返回」。

**于是**「共七行」。

**再看「签名表的『值』列返回那行」**——**于是**「写 `Ordering`」。

**于是**「不是完整路径」。

**再看「导入表里 `Ordering` 一栏的形态」**——**于是**「是 `std::cmp` 下的类型」。
## 怎么实现的

### 为什么先比迭代器

**`WeightedScoreValue::compare_partial(left_it, right_it)`**——**于是**「先按命中的加权分值序列比较」。 **它返回 `Option<Ordering>`**——**于是**「可能是 `None`」。 **本页不展开 `compare_partial` 何时给 `None`**——**于是**「只知道 `None` 会落到全局分」。

### 为什么兜底用 `unwrap_or_else` 而不是 `unwrap_or`

**`unwrap_or_else(|| { … })` 的闭包只在 `None` 时执行**——**于是**「有 `Some` 时不计算 `partial_cmp`」。 **于是**「能省掉一次比较」。 **于是**「`unwrap_or` 会先算出值」。 **注意闭包里用了 `||` 而非 `|_|`**——**于是**「闭包不接收任何参数」。

### 为什么第二段 `.unwrap()` 是安全的（按本页能说的）

**`.unwrap()` 断言 `partial_cmp` 给 `Some`**——**于是**「本页作者推断两分数不会是 `NaN`」——**但本页不保证**。 **于是**「这是推断、不是源码保证」。

### 为什么返回 `Ordering` 而不是 `Option<Ordering>`

**函数返回 `Ordering`**——**于是**「调用方拿到的不是 `Option`」。 **于是**「两段的 `None` 都被处理掉了」。 **于是**「第一段 `None` 走闭包、第二段直接 `unwrap`」。

### 本页不展开的

**`WeightedScoreValue` 的定义**、**`compare_partial` 的实现**、**谁调 `compare`**、**联邦搜索怎么排序的**——**本页没读**。


**再看「文件第一行 `use std::cmp::Ordering`」**——**于是**「导入 `Ordering`」。

**于是**「第二行是 `WeightedScoreValue`」。

**再看「`WeightedScoreValue::compare_partial` 是关联函数」**——**于是**「用 `::` 调、不是哪个实例的方法」。

**于是**「收两个迭代器作为实参」。

**再看「`unwrap_or_else` 的闭包没有参数名」**——**于是**「`|| { … }`」。

**于是**「闭包只捕获两个全局分」。

**再看「`right_weighted_global_score` 以 `&` 传入 `partial_cmp`」**——**于是**「`partial_cmp(&right…)`」。

**于是**「左边是值、右边是引用」。

**再看「闭包里拆成三行的写法」**——**于是**「左分、`.partial_cmp(`, 右分与 `&`」。

**于是**「与源码排版一致」。

**再看「函数没有 `mut` 形参」**——**于是**「四个形参都不可变绑定」。

**于是**「迭代器在调用处可能已被 `mut`」。

**再看「`pub fn` 一行写完签名开头」**——**于是**「参数跨行列出」。

**于是**「每个参数一行或两行」。

**再看「文件里没有 `#[inline]`」**——**于是**「没有给调用方的内联提示」。

**于是**「也不跨 crate 内联」。

**再看「`unwrap_or_else` 后面跟着缩进两格的闭包」**——**于是**「与 `compare_partial(...)` 同行开始、闭包体换行」。

**于是**「末尾 `})` 收尾」。

**再看「`compare_partial` 的返回是 `Option<Ordering>`」**——**于是**「`.unwrap_or_else` 吃它正好」。

**于是**「类型对得上」。

**再看「闭包里的 `partial_cmp` 调用右侧参数」**——**于是**「写了 `&right_weighted_global_score`」。

**于是**「带引用」。

**再看「`compare` 的签名是否带 `where`」**——**于是**「没有。泛型直接写在 `impl Iterator` 上」。

**于是**「不用 `where` 子句」。
## 一次操作里数据怎么变

**再看「第一段拿到 `Some(ord)` 时 `ord` 是什么」**：**就是 `compare_partial` 给出的那个 `Ordering`。**


**再看「`left_it` 与 `right_it` 被 `compare_partial` 消费后」**：**本页不推断它们之后能否再用。**


**再看「`partial_cmp` 是 `f64` 的方法`」**：**它是 `PartialOrd` trait 给浮点实现的方法。**

**于是**「它的返回值类型是 `Option<Ordering>`」。


**再看「进入函数时两个迭代器的状态」**：**本页并不假设它们已经耗尽或者为空，直接交给 `compare_partial` 处理。**

**于是**「后者怎么处理空迭代器本页同样不展开」。


**调用 `compare(left_it, left_global, right_it, right_global)`**：进入函数。

**第一段**：`WeightedScoreValue::compare_partial(left_it, right_it)` → `Some(ord)` 或 `None`。

**拿到 `Some(ord)`**：`unwrap_or_else` 返回 `ord`——**于是**「闭包不执行」。

**拿到 `None`**：执行闭包 → `left_global.partial_cmp(&right_global)` → `Option<Ordering>` → `.unwrap()` → `Ordering`。

**返回**：`Ordering`。

**两个迭代器**：被 `compare_partial` 消费——**于是**「本页不推断它们是否被消耗完」。


**下面按五步各走一遍。**

**先调用** → 进函数。

**再第一段** → `compare_partial` 给 `Option`。

**`Some(ord)`** → 直接用、闭包不跑。

**`None`** → 闭包比全局分再 `unwrap`。

**返回** → `Ordering`。

**再看「调用那步的四个实参」**——**于是**「两个迭代器、两个 `f64`」。

**于是**「左右各一对」。

**于是**「顺序是左迭代器、左分、右迭代器、右分」。

**再看「第一段那步」**——**于是**「`compare_partial(left_it, right_it)` 返回 `Option<Ordering>`」。

**于是**「可能是 `Some` 也可能是 `None`」。

**于是**「由 `unwrap_or_else` 分派」。

**再看「`Some(ord)` 那步」**——**于是**「`unwrap_or_else` 返回 `ord`」。

**于是**「不看两个全局分」。

**于是**「闭包不执行」。

**再看「`None` 那步」**——**于是**「执行闭包」。

**于是**「`partial_cmp` 返回 `Option<Ordering>`」。

**于是**「`.unwrap()` 取出 `Ordering`」。

**再看「两个迭代器在第一步就被消费」**——**于是**「`compare_partial` 收它们」。

**于是**「闭包不再碰它们」。

**于是**「是否消耗完本页不推断」。

**再看「返回那步的 `Ordering`」**——**于是**「是 `std::cmp::Ordering`」。

**于是**「`Less`、`Equal`、`Greater` 之一」。

**于是**「可给排序用」。

**再看「`compare` 被调用那儿」**——**于是**「四个实参按签名顺序传」。

**于是**「本页没读调用处」。

**于是**「只说顺序」。

**再看「第一段 `Some(ord)` 时」**——**于是**「`unwrap_or_else` 直接把 `ord` 交回来」。

**于是**「不执行闭包、不算 `partial_cmp`」。

**于是**「返回 `ord`」。

**再看「`None` 分支里的 `.unwrap()`」**——**于是**「对 `partial_cmp(&right)` 的结果直接取 `Ordering`」。

**于是**「若 `partial_cmp` 给 `None` 就 panic」。

**于是**「本页推断仅 `NaN` 才会」。

**再看「两段比较都只需要左边的第一个参数与右边的第一个参数」**——**于是**「迭代器把 `left_it`、`right_it` 给 `compare_partial`」。

**于是**「两个全局分只在闭包里用」。

**再看「`compare_partial` 的 `left_it` 与 `right_it` 谁先」**——**于是**「左边那个在实参列表里排在前面、右边在后」。

**于是**「与全局分比较的左右方向一致」。
## 关键取舍

- **先比迭代器、平手退到全局分。** 细粒度优先；代价是「`compare_partial` 返回 `Option`」。
- **用 `unwrap_or_else` 懒求值。** `Some` 时不跑闭包；代价是「写法略长」。
- **第二段 `.unwrap()`。** 简化返回；代价是「`NaN` 时 panic」——**本页推断**。
- **参数用 `impl Iterator`。** 泛型灵活；代价是「单态化」。
- **全局分是 `f64`。** 浮点比较；代价是「可能 `None`」。
- **返回 `Ordering`。** 调用方直接可用；代价是「本函数内消化了 `Option`」。
- **`WeightedScoreValue` 从 `meilisearch_types` 引入。** 复用类型；代价是「跨 crate 依赖」。
- **函数只 12 行。** 一眼看完；代价是「比较细节在别处」。


**文件只有 12 行**——**于是**「一个函数、没有别的」。

**`compare_partial` 是静态方法**——**于是**「比较逻辑不挂在实例上」。

**闭包只捕获两个 `f64`**——**于是**「不捕获迭代器」。

**`partial_cmp` 右边传引用**——**于是**「`f64` 的 `Copy` 也能对」。

**闭包体换行排版**——**于是**「一行放不下」。

**形参不写 `mut`**——**于是**「签名短」。

**参数竖排**——**于是**「四个参数易读」。

**没有 `#[inline]`**——**于是**「不在本页讨论内联」。

**`unwrap_or_else` 链式调用**——**于是**「一行表达两段比较」。

**`.unwrap_or_else` 吃 `Option<Ordering>`**——**于是**「返回 `Ordering`」。

**闭包只一句 `partial_cmp` 后 `unwrap`**——**于是**「尽量短」。

**不用 `where` 子句**——**于是**「签名更紧凑」。
## 边界与常见误解
- **`Some(ord)` 直接返回，不再做别的比较。** 连两个全局分都不会去看。
- **本文件只定义 `compare` 这一个函数。** 没有 `#[derive]`、也没有结构体。
- **`compare` 是模块 `weighted_scores` 的公开函数。** 从这个文件名也能看出模块的名字。

- **第一段是 `WeightedScoreValue::compare_partial`。** 并不是 `partial_cmp` 方法。
- **只有第一段返回 `None` 时才用全局分。** `Some` 时不看全局分。
- **第二段 `.unwrap()` 可能 panic。** 本页推断因分数不会是 `NaN`——未验证。
- **闭包用 `||` 而不是 `|_|`。** `unwrap_or_else` 的闭包不收参数。
- **本页不展开 `compare_partial` 何时给 `None`。** 只说 `None` 落到全局分。

- **三张表：函数签名、两段比较、导入。** 三张表的形状都清楚。
- **第一段是 `WeightedScoreValue::compare_partial`。** 并不是 `partial_cmp` 方法。
- **返回 `Ordering`、不是 `Option`。** 两个 `None` 都在这个函数内部被处理了。
- **参数顺序：左迭代器、左分、右迭代器、右分。** 左右各一对。
- **两个迭代器都是 `impl Iterator`。** 泛型、任意产出 `WeightedScoreValue`。
- **第一段结果是 `Option<Ordering>`。** 可能 `Some` 也可能 `None`。
- **`unwrap_or_else` 负责分派两段。** 第二段是 `partial_cmp` 加 `unwrap`。
- **签名表返回那一行是 `Ordering`。** 不是 `Option<Ordering>`。
- **拿到 `Some(ord)` 时不看两个全局分。** 闭包不执行。
- **导入表两行：`std::cmp` 与 `meilisearch_types`。** 各一行。
- **`None` 时闭包里的 `partial_cmp` 再 `.unwrap()`。** 最终拿到 `Ordering`。
- **两段比较表两行：第一段与兜底。** 结果类型各一行。
- **闭包不再碰两个迭代器。** 是否消耗完本页不推断。
- **左右两个迭代器泛型一致、都产 `WeightedScoreValue`。** 写的是同一个形态。
- **返回的 `Ordering` 是 `std::cmp::Ordering`。** 三个值之一。
- **两段比较表三列：段、表达式、结果类型。** 每列两行。
- **调用处本页没读。** 只说实参顺序按签名。
- **`Some(ord)` 时不执行闭包、也不算 `partial_cmp`。** 直接返回 `ord` 这一种排序值结果。
- **`WeightedScoreValue` 本文件只引用、不定义。** 导入表一行它。
- **`None` 分支里的 `.unwrap()` 若 `partial_cmp` 给 `None` 就 panic。** 本页推断仅 `NaN` 会。
- **表达式列都含方法名。** 第一段 `compare_partial`、第二段 `partial_cmp`。
- **签名表共七行。** 函数名、可见性、四个参数、返回。
- **两个全局分只在闭包里用。** 第一段根本就不去看它们。
- **签名表的『值』列返回那行写 `Ordering`。** 不写完整路径。
- **`compare_partial` 实参左在前、右在后。** 与全局分比较方向一致。
## 源码落点

- [签名与导入](/D:/opensource-repos/search/meilisearch/crates/meilisearch/src/search/federated/weighted_scores.rs#L1-L12)：`Ordering`、`WeightedScoreValue`、四个形参、返回 `Ordering`。
- [方法体](/D:/opensource-repos/search/meilisearch/crates/meilisearch/src/search/federated/weighted_scores.rs#L10-L15)：`compare_partial(left_it, right_it)`、`unwrap_or_else(|| …)`、`partial_cmp(&right_weighted_global_score).unwrap()`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/meilisearch/src/search/federated/weighted_scores.rs`，本页所有符号的出处。
- [Meilisearch 官方文档](https://www.meilisearch.com/docs)：本页只用它说明 Meilisearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Meilisearch 的 `weighted_scores::compare`：四个实参（两个 `WeightedScoreValue` 迭代器、两个 `f64` 全局分），返回 `Ordering`；体是 `compare_partial(...)` 的 `Option` 经 `unwrap_or_else` 分派——`None` 时用 `partial_cmp` 比全局分再 `unwrap`。需要记住三条边界——**先比迭代器、`None` 才看全局分**、**闭包用 `||` 懒求值**、**第二段 `unwrap` 可能 panic（推断）**。
