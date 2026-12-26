---
project: sonic
feature: pretty-rwlock-and-query-types
title: "一个只给调试打印用的读写锁包装：试读一次、三种结果（拿着、被毒、别人锁着）、数据为空时的内联分支；以及那边一堆查询与列表的类型别名"
page_type: feature
schema_version: 2
refs:
  - path: core/src/util/fmt.rs
    symbols: [PrettyLock, Locked, Unlocked, Poisoned, AsPrettyRwLock, Debug, fmt, try_read, TryLockError, WouldBlock, RwLock]
  - path: core/src/executor/types.rs
    symbols: [QueryGenericLang, Enabled, Disabled, QuerySearchLimit, QuerySearchOffset, PushAssumeNew, QueryMatchScore, QueryResultScore, QueryMetaData, ListMetaData, from_value, into_lang_opt, Lang]
---

# 一个只给调试打印用的读写锁包装：试读一次、三种结果（拿着、被毒、别人锁着）、数据为空时的内联分支；以及那边一堆查询与列表的类型别名

## 先讲个场景

一个 `RwLock` 用 `{:?}` 打印时**不会告诉你「现在是不是有人拿着它」**——**它只打印里面那个值。** **而排查并发问题时、往往正想看「那一刻有没有人锁着它」。**

**于是有一个包装：它实现 `Debug`、在打印时去试读一次锁、把三种结果分别打印出来。** **另一面是一组「查询那边到处用的短类型名」——**一堆类型别名。


第二层麻烦是**「查询那边一堆相同类型的短名字」**：一堆 `f32`、`u16`、`u32` 与一堆小元组。

**下面逐个看。**

这是一组很短的调试与查询辅助、放在一起说明。


**这一节到此。**

**下面各看一行。**

**下面是三处细节。**

**下面按「调试辅助」与「查询类型」两段分开讲，一段一段地来看细节。**

**下面正题。**

**一句结束：一个调试打印辅助、一组给查询与列表用的短类型名；两样各自不到一百行，放在同一页里也不算长。**
## 一句话职责

`AsPrettyRwLock<'this, T>` 是一个 `#[repr(transparent)]` 的借用包装（里面 `&RwLock<T>`）；`Debug` 实现里对锁 `try_read()` 分三支，写进一个 `PrettyLock<T>` 枚举（`Locked` / `Unlocked { data, poisoned }` / `Poisoned { data }`），再按「那个值的字节数是否大于一」决定怎么打印。`executor/types.rs` 是一组 `pub type` 别名与一个两变体的 `QueryGenericLang` 枚举。

## 机制是什么

### 一次 `try_read()` 分出三支

```
let val = match self.0.try_read() {
    Ok(guard) => PrettyLock::Unlocked { data: guard, poisoned: false },
    Err(TryLockError::Poisoned(err)) => PrettyLock::Poisoned { data: err.into_inner() },
    Err(TryLockError::WouldBlock) => PrettyLock::Locked,
};
```

**三支**：

| 分支 | 含义 | 装进枚举的变体 |
|---|---|---|
| `Ok(guard)` | 此刻没人写锁（也没人写） | `Unlocked { data: guard, poisoned: false }` |
| `Poisoned(err)` | 有人写锁崩了 | `Poisoned { data: err.into_inner() }` |
| `WouldBlock` | 有人正拿着（写锁） | `Locked` |

**「`WouldBlock` → `Locked`」这条**：**那一段没有 `data`**——**于是锁着时不打印值、只打印一个「锁着」。**

**「`Poisoned` → `err.into_inner()`」这条**：**把「被毒」的那个错误里的数据取出来**——**于是仍然能打印里面那个值。** **这条很重要：被毒不等于打不出来。**

**那个枚举整体叫 `PrettyLock<T: Debug>`**——**它有三个变体**：`Locked` 没有携带数据、另外两个带 `data`。**而两个带的那个 `Unlocked` 还多一个 `poisoned: bool` 字段**——**不过这一行传的是 `false`。**

**「`try_read`」而不是 `read`**——**于是打印这件事不会阻塞**：**拿不到就直接说「锁着」。** **这条是「打印」这件事不改变系统状态的前提。**

<figure class="wiki-viz" data-viz="sonic-f26-pretty-rwlock-three-cases" data-kind="flow-chart" data-title="一个用来打印锁的调试辅助"></figure>

<figure class="wiki-viz" data-viz="sonic-f26-query-type-aliases" data-kind="matrix-grid" data-title="一组短名：每个都是一个真实类型"></figure>

### `#[repr(transparent)]` 与那个生命周期

**这个包装只有一个字段**——`&'this RwLock<T>`；**`#[repr(transparent)]` 说明它在内存布局上等同于那个引用。** **于是「包一层」不改变大小与对齐。**

**那个 `'this` 让它的生存期绑定到那个锁**——**于是「打印」不会超过那把锁存在的时间。**

### 那个「字节数是否大于一」的分支

```
if std::mem::size_of::<T>() > 1 { fmt::Debug::fmt(&val, f) } else { write!(f, "{val:?}") }
```

**两个分支其实打印的是同一个枚举**——**差别在「怎么调那个 `Debug`」：** **大的用 `fmt::Debug::fmt(&val, f)`（直接写进那个格式化器）；小的用 `write!(f, "{val:?}")`。** **这条差别本页只按代码确认，不判断它为何存在。**

**那行注释说「没有有意义的状态就内联打」**——**于是这个分支是按「那个值的字节数」判断的。** **注意 `size_of::<T>() > 1` 说的是**那个值**的类型大小、不是「有没有字段」。**

### `executor/types.rs` 的那组别名

| 别名 | 真实类型 | 含义（按名字） |
|---|---|---|
| `QuerySearchLimit` | `u16` | 查询的上限 |
| `QuerySearchOffset` | `u32` | 查询的偏移 |
| `PushAssumeNew` | `bool` | 推送时假设是新的 |
| `QueryMatchScore` | `f32` | 匹配分 |
| `QueryResultScore` | `f32` | 结果分 |

**五个别名、三个词**：**两个查询位置（上限用 `u16`、偏移用 `u32`）**——**两个分（`f32`）**——**一个布尔（「假设新」）。**

**两个分是分开的两个别名、类型相同（`f32`）**——**于是「匹配分」与「结果分」在类型上不可区分。** **这条是别名的常态。**


把这两层放在一起看，这一页的主题是**「工具与类型的杂项小件」**：一个调试辅助、一组别名。

**那个 `T: fmt::Debug` 约束**——**于是 `AsPrettyRwLock` 只能包「能调试打印」的值。**

**那个 `slice` 与 `write` 两条**——**一个给值、一个给格式化器。**

**那个 `PrettyLock` 的 `Poisoned` 与 `Unlocked.poisoned` 两处都在说「毒」**——**本页只按代码说。**

**那个 `#[allow(dead_code)]` 挂在 `PrettyLock` 枚举上**、不在包装上。

**那个 `into_lang_opt` 消费枚举**——于是不能再用原来那个值。

**那个 `would_block` 不改锁**——**于是它不碰那个守卫。**

**那个 `would_block` 不取数据**、于是它不碰那个守卫。
## 数据结构长什么样

### `PrettyLock<T: Debug>` 的三个变体

```
enum PrettyLock<T: fmt::Debug> { Locked, Unlocked { data: T, poisoned: bool }, Poisoned { data: T } }
```

**三个变体里两个带数据、一个不带**——**而那个「带数据」的把「有没有被毒」也用字段表示（在 `Unlocked` 里是 `poisoned: bool`、而 `Poisoned` 是另一个变体）。** **这条让人想：`poisoned: bool` 与那个 `Poisoned` 变体是否重复——本页只按代码确认这个结构。**

**这个枚举上面标了 `#[allow(dead_code)]`**——**于是它没被用到时不告警。**

### 一个你没见过的 `T`：`RwLockReadGuard`

**在 `Ok(guard)` 那一支里、`data` 装的是一个读守卫**——**于是那个枚举在那一刻**拿着**一把读锁。** **而它是在 `match` 之后才被打印、然后随那个 `val` 一起被丢。** **于是「打印期间」它一直持有那把读锁。**

**本页只按代码确认这一条「`data` 是守卫、不是原生值」。**

### 两组元组别名

```
type QueryMetaData = (Option<QuerySearchLimit>, Option<QuerySearchOffset>, Option<QueryGenericLang>);
type ListMetaData = (Option<QuerySearchLimit>, Option<QuerySearchOffset>);
```

**查询那组三项（上限、偏移、语言）、列表那组两项（没有语言）。** **两项都是 `Option`**——**于是「没给」与「给了某个值」分开。** **而列表那组与查询那组差了最后一项——**「列表不需要语言」。

### `QueryGenericLang` 的两个变体

```
pub enum QueryGenericLang { Enabled(Lang), Disabled }
```

**一个带 `whatlang::Lang`、一个不带。** **`Disabled` 的意思是「不做语言识别」。**

### 那个 `from_value` 的解析

```
if value == "none" { Some(QueryGenericLang::Disabled) } else { Lang::from_code(value).map(QueryGenericLang::Enabled) }
```

**字符串 `"none"` 解析成 `Disabled`——**其余交给 `Lang::from_code`（一个语言代码）**。** **于是「不启」有一个专门的字符串、而不是「认不出」。**

### `into_lang_opt`

**一个方法把 `QueryGenericLang` 转成 `Option<Lang>`**——**于是 `Enabled(lang)` → `Some(lang)`、`Disabled` → `None`。** **这条让「不启」与「没给」在上游同形（都是 `None`）。**


### 那个 `poisoned: bool` 为什么在 `Unlocked` 里

**`Unlocked { data, poisoned: false }`**——**这一行总是给 `false`。** **于是那个字段在这个文件里只出现为假。** **本页只确认这个字面量、不推断它在别处是否被用。**

### 两个元组里的 `Option`

**`QueryMetaData` 三个 `Option`、`ListMetaData` 两个 `Option`**——**于是「没给上限」与「给了 0」是两回事（若 `0` 是合法上限）。**

### 那三个词的 `u16` 与 `u32`

**上限用 `u16`、偏移用 `u32`**——**于是「上限最大六万多、偏移可以到四十亿」。** **本页只按类型确认。**

**一个枚举与一组别名。**

**一个借用包装、三个变体、五个别名。**

**一段借用与一组别名。**

**一个辅助类型、一组短名。**

**枚举三支、别名五个。**

**这一节的三个数：三支、五个、两个。**

**一个枚举与一组短名。**

**那个 `into_lang_opt` 是消费式的。**

**两个元组、一个枚举。**

**`ListMetaData` 只有两项。**

**五个别名各一个真实类型。**

**一份借用、两个元组、一个枚举，再加一个三变体的辅助枚举。**

**借用的那层有生命周期、枚举那层有类型参数、被借的那个锁也有类型参数。**
## 怎么实现的

### 为什么用 `try_read` 而不是 `read`

**`read` 在有人写锁时会阻塞**——**于是「打印」这件事会把正在读写的那一方卡住。** **用 `try_read` 则直接返回 `WouldBlock`、打印成「锁着」。

**这条是调试辅助「不该改变被观察系统」的一个具体做法。**

### `#[allow(unused_qualifications)]`

**`fmt::Debug::fmt` 那个调用前面有这条属性**——**它在说「别警告我写了全路径」。** **本页只按属性名确认。**

### 本页不展开的

**`QueryGenericLang` 的另一半方法（`into_lang_opt` 之后那些）** 不在本页。


**`fmt.rs` 里那个 `#[allow(unused_qualifications)]` 只加在那一次调用上**——**不是整个函数。**

**`into_lang_opt` 的签名是 `self` 而不是 `&self`**——**于是它消费那个枚举。**

**`from_value` 收一个 `&str`**——**于是它是「字符串进、枚举出」。**

**在这个文件里那个 `from_value` 只比对 `"none"`**——**其余不算特殊。**
## 一次操作里数据怎么变

**打印一个没人拿着的 `RwLock<整数>`**：`try_read()` → `Ok(guard)` → `PrettyLock::Unlocked { data: guard, poisoned: false }` → 若那个整数的大小不大于一（`u8` 是 1）、走 `write!(f, "{val:?}")`。

**打印一个正被别的线程写着的锁**：`try_read()` 返回 `Err(WouldBlock)` → `PrettyLock::Locked` → 打印出来是「锁着」、**不写任何数据**。

**打印一个被毒的锁**：`Err(Poisoned(err))` → `PrettyLock::Poisoned { data: err.into_inner() }` → **仍然能打印里面那个值**。

**解析一段语言字符串**：`"none"` → `Disabled`；`"eng"` → `Enabled(Lang::from_code("eng"))`；一个不认识的代码 → `from_code` 返回 `None` → 整个 `from_value` 返回 `None`。


第六条是「打印一个 `RwLock<String>`」：**它的大小远大于一**——**于是走 `fmt::Debug::fmt(&val, f)` 那条。**

第七条是「打印一个 `RwLock<()>`」：**`()` 的大小是零**——**于是走 `write!` 内联那条。**

第八条是「`from_value` 收到一个空串」：**`Lang::from_code("")` 返回 `None`**——**于是整个返回 `None`、不是 `Disabled`。**

第九条是「打印一个被人持着读锁的 `RwLock`」：**`try_read` 也可能成功（多个读可以同时）**——**于是它照样打印出值。** **「锁着」这个结论只在有人写锁时成立。**

第十条是「`into_lang_opt` 对一个 `Enabled` 值」：**返回 `Some(lang)`**——**于是语言识别启用了、并把那个语言带出去。**

第十一条是「`into_lang_opt` 对一个 `Disabled`」：**返回 `None`**。

第十二条是「打印一个 `RwLock<u8>`」：**大小是一**——**于是走 `write!` 内联那条。**

第十三条是「打印一个 `RwLock<(u8,u8)>`」：**大小是二**——**于是走 `fmt::Debug::fmt` 那条。** **这条说明分界在「大于一」。**

第十四条是「一个 `Lang` 值被 `Enabled` 包起来」：**它是 `whatlang` 那个库的语言枚举**——**于是「哪个语言」由那个库定。**

第十五条是「`from_value` 收到 ``"en"``」：**`Lang::from_code` 认这个代码**——**于是得 `Enabled(English)` 之类。**

第十六条是「一个 `QueryMetaData` 的三项全是 `None`」：**三样都不给**——**于是「用默认上限与偏移、不做语言识别」。**

第十七条是「`QueryGenericLang::Enabled` 的 `Lang` 被 `into_lang_opt` 拿出去」：**给了下游一个 `Option`**——**于是下游可以 `if let Some(lang)`。**

第十八条是「打印一个 `RwLock<bool>`」：**大小是 1**——**于是走内联那条打印路径。**

第十九条是「`from_value` 收到 `"None"`（大写）」：**不匹配那个小写的 `"none"`**——**于是交给 `from_code`、返回 `None`。**

第二十条是「`Disabled` 被 `into_lang_opt` 转完」：**得 `None`**——**于是下游「没给语言」与「不启」得到同一个值。**

第二十一条是「`QueryResultScore` 是 `f32`」：**浮点、能表示小数**——**于是与 `QueryMatchScore` 同型。**

第二十二条是「`ListMetaData` 只有两项」：**它没有语言那一项**——**于是列出词时不做语言识别。**
## 关键取舍

- **用 `try_read` 而不是 `read`。** 打印不阻塞；代价是「别人拿着」时看不到数据。
- **三支枚举而非直接打印。** 三种情形各有各的形态；代价是枚举里那段 `poisoned: bool` 看着多余。
- **被毒时仍取数据打印。** 能读到值；代价是 `into_inner` 绕过了毒标记。
- **`#[repr(transparent)]`。** 布局零开销；代价是生命周期那一个约束。
- **按 `size_of::<T>()` 分两条打印路径。** 小的内联打；代价是「按字节数」这个判断有点粗。
- **别名单独立定义。** 类型意图清楚；代价是「两个分都是 `f32`」在类型上分不开。
- **`"none"` 是 `Disabled` 的专用字符串。** 不启有专门写；代价是它不能当语言代码。
- **`into_lang_opt` 让 `Disabled` 与「没给」同形。** 上游简单；代价是丢了「明确不启」这一信息。


八条取舍的共同背景是**这一页两样东西都很小**：一处调试辅助、一组类型别名。

还有：**那个 `enabled` 变体带数据、`disabled` 不带**——于是「是否启用」用两个变体、不是一个布尔。

**那个 `would_block` 不取数据**——**于是它不碰那个守卫，这一点本页只按代码确认。****
## 边界与常见误解

- **打印不阻塞、也不加锁。** 用 `try_read`。
- **别人拿着时打印「锁着」、没有数据。** 那条分支不带 `data`。
- **被毒时仍能打印数据。** `Poisoned` 分支取 `into_inner`。
- **那个枚举上写了 `#[allow(dead_code)]`。** 没用到时不告警。
- **两个分的别名类型相同。** 都是 `f32`。
- **`"none"` 是 `Disabled` 的专用字符串。** 不是「没给」。
- **`Disabled` 经 `into_lang_opt` 变 `None`。** 与「没给」同形。

- **`()` 这类大小为零的值走内联打印。** 大小不大于一。
- **空串不等于 `"none"`。** 空串解析失败。
- **有人持读锁时照样能试读成功。** 「锁着」只在写锁时。
- **`Disabled` 经 `into_lang_opt` 得 `None`。** 与「没给」同形。
- **大小为一或零走内联打印。** 分界是大于一。
- **`Lang` 来自 `whatlang`。** 本页不展开那个库。
- **`from_value` 收语言代码。** `"en"` 之类。
- **三项全 `None` 的元组是合法的。** 各用默认。
- **`into_lang_opt` 给下游一个 `Option`。** 下游自己判。
- **三项全 `None` 的元组**、各用默认。
- **`bool` 大小的值走内联打印。** 大小是一。
- **`#[allow(dead_code)]` 挂在 `PrettyLock` 上。** 不在包装上。
- **那个 `into_lang_opt` 消费枚举。** 用完就没。
- **`would_block` 那条不取数据。** 只打一个「锁着」。
- **`Disabled` 与「没给」同形。** 都是 `None`。
- **两个分都是浮点。** 类型相同。
- **`ListMetaData` 没有语言那一项。** 列表不做语言识别。
- **`QueryMetaData` 三项、`ListMetaData` 两项。** 列表少语言。
- **`PushAssumeNew` 是一个布尔别名。** 与两个分同型。
## 源码落点

- [`PrettyLock` 三个变体与 `#[allow(dead_code)]`](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L8-L15)：`Locked`、`Unlocked { data: T, poisoned: bool }`、`Poisoned { data: T }`。
- [`AsPrettyRwLock` 的 `#[repr(transparent)]` 与那个借用字段](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L18-L20)：`pub(crate) struct AsPrettyRwLock<'this, T>(pub &'this std::sync::RwLock<T>);`。
- [`try_read` 的三支与枚举构造](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L22-L38)：`match self.0.try_read()`、`Err(TryLockError::Poisoned(err)) => ... err.into_inner()`、`Err(TryLockError::WouldBlock) => PrettyLock::Locked`。
- [按大小分的那两条打印路径](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L41-L48)：`if std::mem::size_of::<T>() > 1 { fmt::Debug::fmt(&val, f) } else { write!(f, "{val:?}") }`。
- [五个类型别名与两组元组](/D:/opensource-repos/search/sonic/core/src/executor/types.rs#L16-L30)：`QuerySearchLimit = u16`、`QuerySearchOffset = u32`、`QueryMatchScore = f32`、`QueryResultScore = f32`、`QueryMetaData`/`ListMetaData` 那两个 `Option` 元组。
- [`QueryGenericLang` 的两个变体与 `from_value`](/D:/opensource-repos/search/sonic/core/src/executor/types.rs#L3-L8)：`Enabled(Lang)`/`Disabled`、`if value == "none" { ... } else { Lang::from_code(value).map(...) }`。
- [`into_lang_opt` 的签名](/D:/opensource-repos/search/sonic/core/src/executor/types.rs#L36-L38)：`pub fn into_lang_opt(self) -> Option<Lang>`。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/util/fmt.rs` 与 `core/src/executor/types.rs`，本页所有符号的出处。
- [`TryLockError` 参考](https://doc.rust-lang.org/std/sync/struct.TryLockError.html)：本页用它确认「`Poisoned` 与 `WouldBlock` 是这个枚举的两种变体」这条语义。

## 与主核 / AI 的关系

这一页是一处「让 `Debug` 打印更有用」的小技巧（试读锁、三支结果、不阻塞），加上查询那一侧的一组类型别名。需要记住的三条边界是——打印用的是 `try_read`（不阻塞，别人拿着时就只说「锁着」）、被毒时仍会 `into_inner` 把值打出来、以及 `Disabled` 经 `into_lang_opt` 会变成 `None` 而与「没给」同形。把第三条忘了，会在上游把「明确不启语言识别」当成「调用方没指定」而补上一个默认值。
