---
project: sonic
feature: executor-query-types
title: "Sonic executor 的 types.rs（core/src/executor/types.rs，53 行）：enum QueryGenericLang { Enabled(Lang), Disabled }（Lang 来自 whatlang）；七个类型别名 QuerySearchLimit=u16、QuerySearchOffset=u32、PushAssumeNew=bool、QueryMatchScore=f32、QueryResultScore=f32；QueryMetaData=(Option<QuerySearchLimit>, Option<QuerySearchOffset>, Option<QueryGenericLang>)、ListMetaData=(Option<QuerySearchLimit>, Option<QuerySearchOffset>)；from_value(\"none\")→Disabled、否则 Lang::from_code(value).map(Enabled)；into_lang_opt 把 Disabled 变 None、Enabled(l) 变 Some(l)；测试覆盖 none/fra/xxx"
page_type: feature
schema_version: 2
refs:
  - path: core/src/executor/types.rs
    symbols: [whatlang, Lang, derive, Debug, PartialEq, enum, QueryGenericLang, Enabled, Disabled, QuerySearchLimit, u16, QuerySearchOffset, u32, PushAssumeNew, bool, QueryMatchScore, f32, QueryResultScore, QueryMetaData, Option, ListMetaData, impl, from_value, value, Some, Lang, from_code, map, into_lang_opt, match, Self, None, mod, tests, use, super, it_parses_generic_lang_from_value, assert_eq, none, fra, xxx, Lang, Fra]
---

# Sonic executor 的 types.rs（core/src/executor/types.rs，53 行）：enum QueryGenericLang { Enabled(Lang), Disabled }（Lang 来自 whatlang）；七个类型别名 QuerySearchLimit=u16、QuerySearchOffset=u32、PushAssumeNew=bool、QueryMatchScore=f32、QueryResultScore=f32；QueryMetaData=(Option<QuerySearchLimit>, Option<QuerySearchOffset>, Option<QueryGenericLang>)、ListMetaData=(Option<QuerySearchLimit>, Option<QuerySearchOffset>)；from_value("none")→Disabled、否则 Lang::from_code(value).map(Enabled)；into_lang_opt 把 Disabled 变 None、Enabled(l) 变 Some(l)；测试覆盖 none/fra/xxx

## 先讲个场景

**再看「它在 Sonic 的 executor 里」**：**`types.rs` 只有类型与构造器，没有执行逻辑。**

**于是**「它是给人看数据形状的」。


**再看「文件在 `core/src/executor/types.rs`」**：**它是 executor 模块下一个独立文件，不在 `mod.rs` 里。**

**于是**「本页只读它一个」。


**再看「文件里那句 `use whatlang::Lang;`」**：**本页只用来说明 `Lang` 来自 whatlang。**

**于是**「其余名字都是本文件自己的」。


Sonic 的 executor 里有几个配套类型：**一个决定「是否按语言筛」的枚举 `QueryGenericLang`，一组 `u16`/`u32`/`f32` 的别名，还有两个元组别名 `QueryMetaData` 与 `ListMetaData`**。 **这一页看 `core/src/executor/types.rs`（53 行）里它们都是什么。**


Sonic 的 executor 里有几个配套类型：**一个决定「是否按语言筛」的枚举 `QueryGenericLang`，一组 `u16`/`u32`/`f32` 的别名，还有两个元组别名 `QueryMetaData` 与 `ListMetaData`**。

**这一页看 `core/src/executor/types.rs`（53 行）里它们都是什么。**

**下面先说表。**

**它在 `core/src/executor/` 目录下**——**于是**「与 `flushb.rs` 等同目录」。

**下面进入正文。**

**再看「版权头」**——**于是**「2019 Valerian Saliou」。

**再看「这个文件在 `executor/mod.rs` 里有没有 `mod types`」**——**于是**本页没读该文件。

**再看「`types.rs` 有没有 `pub use`」**——**于是**「本页没看到」。

**再看「`src/executor/` 下其它文件」**——**于是**「`flushb.rs`、`flusho.rs`、`list.rs`、`suggest.rs` 等」。

**再看「别名表最后一行 `QueryResultScore`」**——**于是**「也是 `f32`」。

**于是**「与 `QueryMatchScore` 一样」。

**再看「`from_value` 的形参名 `value`」**——**于是**「与实参同名习惯」。

**再看「`PartialEq` 为 `assert_eq!` 服务」**——**于是**「测试能用它比较」。

**再看「文件里的 `#[derive(Debug, PartialEq)]`」**——**于是**「两个 derive」。


**它同目录还有 `flushb.rs`、`flusho.rs`、`list.rs`、`suggest.rs` 等文件**——**于是**「本页只看 `types.rs`」。

**下面进入正文。**
## 一句话职责

`core/src/executor/types.rs`（53 行）里：**`#[derive(Debug, PartialEq)] pub enum QueryGenericLang { Enabled(Lang), Disabled }`**，`Lang` 由 `use whatlang::Lang;` 引入；**`pub type QuerySearchLimit = u16;`、`QuerySearchOffset = u32;`、`PushAssumeNew = bool;`、`QueryMatchScore = f32;`、`QueryResultScore = f32;`**；**`QueryMetaData = (Option<QuerySearchLimit>, Option<QuerySearchOffset>, Option<QueryGenericLang>)`** 与 **`ListMetaData = (Option<QuerySearchLimit>, Option<QuerySearchOffset>)`**。 **`impl QueryGenericLang`** 两个方法：**`from_value(value: &str) -> Option<QueryGenericLang>`**——`value == "none"` 给 `Some(Disabled)`、否则 `Lang::from_code(value).map(QueryGenericLang::Enabled)`；**`into_lang_opt(self) -> Option<Lang>`**——`Enabled(lang) => Some(lang)`、`Disabled => None`。 文件尾 `#[cfg(test)] mod tests` 有一个 `it_parses_generic_lang_from_value`，断言 `"none"`→`Disabled`、`"fra"`→`Enabled(Lang::Fra)`、`"xxx"`→`None`。

## 机制是什么

### 枚举与别名

```
#[derive(Debug, PartialEq)]
pub enum QueryGenericLang {
    Enabled(Lang),
    Disabled,
}

pub type QuerySearchLimit = u16;
pub type QuerySearchOffset = u32;
pub type PushAssumeNew = bool;
pub type QueryMatchScore = f32;
pub type QueryResultScore = f32;
```

**两个变体**——**于是**「要么启用某语言、要么禁用」。 **`Enabled` 带 `Lang` 负载**——**于是**「知道是哪种语言」。 **`Disabled` 不带负载**——**于是**「只是一个标记」。 **`derive(Debug, PartialEq)`**——**于是**「可打印、可比较」。 **五个基础别名**——**于是**「上限 `u16`、偏移 `u32`、标志 `bool`、两个分数 `f32`」。 **于是**「三个整型、一个布尔、两个浮点、一个枚举」。

### 两个元组别名

```
pub type QueryMetaData = (
    Option<QuerySearchLimit>,
    Option<QuerySearchOffset>,
    Option<QueryGenericLang>,
);
pub type ListMetaData = (Option<QuerySearchLimit>, Option<QuerySearchOffset>);
```

**`QueryMetaData` 三项**——**于是**「上限、偏移、语言」。 **`ListMetaData` 两项**——**于是**「没有语言」。 **都包在 `Option` 里**——**于是**「每项都可缺」。 **于是**「查询的元数据是多一个语言项的列表元数据」。

### 两个方法

```
impl QueryGenericLang {
    pub fn from_value(value: &str) -> Option<QueryGenericLang> {
        if value == "none" {
            Some(QueryGenericLang::Disabled)
        } else {
            Lang::from_code(value).map(QueryGenericLang::Enabled)
        }
    }
    pub fn into_lang_opt(self) -> Option<Lang> {
        match self {
            Self::Enabled(lang) => Some(lang),
            Self::Disabled => None,
        }
    }
}
```

**`from_value` 先看字符串是否恰好 `"none"`**——**于是**「是就 `Disabled`」。 **否则交给 `Lang::from_code(value)`**——**于是**「由 whatlang 判语言码」。 **`.map(QueryGenericLang::Enabled)`**——**于是**「认得的码包成 `Enabled`」。 **认不得 `from_code` 返回 `None`**——**于是**「`from_value` 也返回 `None`」。 **`into_lang_opt` 消费 `self`**——**于是**「`Enabled(lang)` → `Some(lang)`、`Disabled` → `None`」。

<figure class="wiki-viz" data-viz="sonic-f30-executor-query-types" data-kind="flow-chart" data-title="Sonic executor 的 types.rs：QueryGenericLang 与一组类型别名"></figure>

## 数据结构长什么样

### 枚举行

| 变体 | 负载 | 语义 |
|---|---|---|
| `Enabled(Lang)` | `Lang`（whatlang） | 按某语言筛 |
| `Disabled` | 无 | 关掉语言筛选 |

**于是**「两个变体」。 **于是**「`Enabled` 带值、`Disabled` 是单元变体」。 **于是**「`derive(Debug, PartialEq)`」。

### 类型别名表

| 别名 | 类型 | 用途 |
|---|---|---|
| `QuerySearchLimit` | `u16` | 结果上限 |
| `QuerySearchOffset` | `u32` | 结果偏移 |
| `PushAssumeNew` | `bool` | 推入时假设新对象 |
| `QueryMatchScore` | `f32` | 匹配分数 |
| `QueryResultScore` | `f32` | 结果分数 |

**于是**「五个基础别名」。 **于是**「两个 `f32` 分数、一个 `u16`、一个 `u32`、一个 `bool`」。 **于是**「上限用 `u16`、偏移用 `u32`」。

### 两个元组别名

| 别名 | 展开 |
|---|---|
| `QueryMetaData` | `(Option<QuerySearchLimit>, Option<QuerySearchOffset>, Option<QueryGenericLang>)` |
| `ListMetaData` | `(Option<QuerySearchLimit>, Option<QuerySearchOffset>)` |

**于是**「`QueryMetaData` 三项、`ListMetaData` 两项」。 **于是**「前者多一个 `Option<QueryGenericLang>`」。 **于是**「顺序是上限、偏移、语言」。

### 两个方法

| 方法 | 收 | 返 |
|---|---|---|
| `from_value(&str)` | `&str` | `Option<QueryGenericLang>` |
| `into_lang_opt(self)` | `self`（消费） | `Option<Lang>` |

**于是**「一个构造、一个转换」。 **于是**「`from_value` 收引用、`into_lang_opt` 收所有权」。


**读完这一节**：**一张枚举行、一张别名表、一张元组表、一张方法表**——**于是**形状清楚。

**「两个变体」**——**于是**「`Enabled(Lang)` 与 `Disabled`」。

**「五个基础别名」**——**于是**「两个 `f32`、一个 `u16`、一个 `u32`、一个 `bool`」。

**「两个元组」**——**于是**「三项与两项」。

**再看「方法表里 `into_lang_opt` 的接收者」**——**于是**「`self`、不是 `&self`」。

**于是**「消费调用者」。

**再看「别名表里那两个 `f32`」**——**于是**「都在一行一个」。

**再看「元组表里 `QueryMetaData` 的两项」**——**于是**「两个 `Option` 与一个 `Option<QueryGenericLang>`」。

**于是**「类型参数写全」。

**再看「别名表『用途』列」**——**于是**「本页按名字推断的用途」。

**于是**「源码没写用例」。

**再看「那 5 个别名里有没有写错的类型」**——**于是**「`QuerySearchLimit` 是 `u16`、`QuerySearchOffset` 是 `u32`」。

**于是**「两个宽度不同」。

**于是**「几个 `f32` 写全」。

**再看「两个元组的字段顺序」**——**于是**「都是『上限、偏移、语言』、后者少语言」。

**于是**「`QueryMetaData` 三项、`ListMetaData` 两项」。

**于是**「顺序固定由类型决定」。

**再看「表里 `QueryGenericLang` 是枚举不是别名」**——**于是**「它可以有方法」。

**于是**「`impl QueryGenericLang` 就在下面」。

**于是**「别名则不能」。

**再看「那张枚举行有没有缺字段」**——**于是**「只有变体、没字段」。

**于是**「无数据成员」。

**于是**「大小由 `Lang` 定」。

**再看「`QueryMetaData` 与 `ListMetaData` 的差别」**——**于是**「只差一个 `Option<QueryGenericLang>` 项」。

**于是**「列表查询不带语言」。

**于是**「带语言项的查询就用前者」。

**再看「`QuerySearchOffset = u32` 那行」**——**于是**「偏移是 `u32`」。

**于是**「上限 `u16`、偏移 `u32`」。

**于是**「两个宽度」。

**再看「别名表的 `PushAssumeNew`」**——**于是**「名字说的是『假设是新的』」。

**于是**「类型是 `bool`」。

**于是**「不是枚举」。

**再看「两张元组表里 `Option` 的层数」**——**于是**「只有一层」。

**于是**「不是 `Option<Option<…>>`」。

**于是**「可空一次」。

**再看「元组表是否可命名」**——**于是**「成员没有名字、靠位置」。

**于是**「要记住顺序」。

**于是**「本页写明了顺序」。
## 怎么实现的

### 为什么 `"none"` 是特殊字符串

**`if value == "none"` 先判**——**于是**「`"none"` 不走 `Lang::from_code`」。 **于是**「它就是关掉语言筛选的写法」。 **于是**「别的字符串才去查语言码」。 **于是**「本页只说字面、不推断有没有别处也写 `none`」。

### 为什么 `from_value` 返回 `Option`

**不认得就给 `None`**——**于是**「`"xxx"` 返回 `None`」。 **于是**「调用方要处理 `None`」。 **于是**「不是报错」。 **于是**「测试里第三条 `assert_eq!(QueryGenericLang::from_value("xxx"), None)` 印证」。

### 为什么 `into_lang_opt` 要 match

**`Enabled(lang)` 给 `Some(lang)`、`Disabled` 给 `None`**——**于是**「把枚举两个变体压成 `Option`」。 **于是**「便于往上放」。 **于是**「测试没测它」。 **于是**「源码里只写了这两个方法」。

### 为什么是 `u16`/`u32` 这样的别名

**`QuerySearchLimit` 是 `u16`**——**于是**「上限一个 `u16`」。 **`QuerySearchOffset` 是 `u32`**——**于是**「偏移能更大」。 **于是**「两个宽度不同」。 **于是**「别名让调用处一眼知道含义」。

### 为什么分数用 `f32`

**`QueryMatchScore` 与 `QueryResultScore` 都是 `f32`**——**于是**「单精度浮点」。 **于是**「不是 `f64`」。 **于是**「本页只按源码记、不推断精度取舍」。

### 为什么 `PushAssumeNew` 也叫别名

**`PushAssumeNew = bool`**——**于是**「它是布尔标志的别名」。 **于是**「不是枚举」。 **于是**「名字读起来像类型、实际是 `bool`」。

### 为什么 `QueryMetaData` 三项都 `Option`

**每项都可缺**——**于是**「调用方可以只给其中几项」。 **于是**「`ListMetaData` 没有语言项」。 **于是**「列表类接口不需要语言筛选」。

### 本页不展开的

**whatlang 的 `Lang` 枚举**、**`Lang::from_code` 的实现**、**谁用这些别名**、**`QueryMetaData` 在哪里被解构**——**本页没读**。


**再看「`use whatlang::Lang;`」**——**于是**「只 import 了这一个名字」。

**于是**「`Lang` 在别处定义」。

**于是**「枚举里用它」。

**再看「`PartialEq` 那条传统」**——**于是**「测试里 `assert_eq!` 要用它」。

**于是**「所以 derive 了 `PartialEq`」。

**于是**「`Debug` 也是」。

**再看「测试的 `use super::*;`」**——**于是**「把本文件名字都引进来」。

**于是**「测试里省前缀」。

**于是**「不用写 `types::`」。

**再看「`QueryGenericLang::Enabled` 那条路径」**——**于是**「`Lang::from_code` 认得 `fra`」。

**于是**「返回 `Some(Lang::Fra)`」。

**于是**「`map` 后 `Enabled(Lang::Fra)`」。

**再看「`into_lang_opt` 的 `match self`」**——**于是**「两臂都有返回」。

**于是**「无通配分支」。

**于是**「若加变体得改」。

**再看「测试模块的 `#[cfg(test)]`」**——**于是**「只在测试构建编」。

**于是**「不占正式构建」。

**再看「为什么 `from_value` 先判 `"none"`」**——**于是**「`"none"` 不是语言码」。

**于是**「得先拦下」。

**于是**「否则 `from_code` 会返回 `None`」。

**再看「`impl QueryGenericLang` 有两个函数」**——**于是**「都是 `pub`」。

**于是**「外部可调用」。

**于是**「无私有方法」。

**再看「文件行数 53」**——**于是**「很短」。

**于是**「其中测试占 20 行」。

**于是**「正文不到 35 行」。

**再看「`from_value` 的 `else` 分支」**——**于是**「返回 `Lang::from_code(value).map(QueryGenericLang::Enabled)`」。

**于是**「一行」。

**于是**「没有中间变量」。

**再看「文件里的注释」**——**于是**「正文没有注释」。

**于是**「只有版权头」。

**于是**「从代码本身读」。

**再看「`into_lang_opt` 用 `Self::`」**——**于是**「不写 `QueryGenericLang::`」。

**于是**「省字」。

**于是**「`match` 两臂都 `Self::`」。

**再看「`pub fn from_value` 的返回 `Option<QueryGenericLang>`」**——**于是**「不是 `Option<Lang>`」。

**于是**「保留 `Disabled` 这一层」。
## 一次操作里数据怎么变

**再看「`from_value` 的两个 `Some` 出口」**：**一个是 `Disabled`、一个是 `Enabled(Lang)`。**

**于是**「出口共三个」。


**再看「`into_lang_opt` 里 `Some(lang)` 的 `lang`」**：**正是 `Enabled` 带来的那个 `Lang`。**

**于是**「不需要变换、原样返回」。


**再看「`Enabled(Lang::Fra)` 那一例」**：**测试拿它与 `QueryGenericLang::from_value("fra")` 的返回值比。**

**于是**「`PartialEq` 的派生让它成立」。


**再看「那句 `Lang::from_code(value).map(QueryGenericLang::Enabled)`」**：**`map` 把 `Some(lang)` 变成 `Some(Enabled(lang))`、`None` 保持 `None`。**

**于是**「一行完成两种情况」。


**再看「`from_value("xxx")` 返回 `None`」**：**它表示这个码 whatlang 不认。**

**于是**「它和 `Disabled` 是两种不同的结果」。


**`QueryGenericLang::from_value("none")`**：**`value == "none"` 为真** → **`Some(Disabled)`**。

**`QueryGenericLang::from_value("fra")`**：**不是 `"none"`** → **`Lang::from_code("fra")` 给 `Some(Lang::Fra)`** → **`.map(Enabled)` → `Some(Enabled(Lang::Fra))`**。

**`QueryGenericLang::from_value("xxx")`**：**不是 `"none"`** → **`Lang::from_code("xxx")` 给 `None`** → **`.map(Enabled)` 仍 `None`** → **返回 `None`**。

**`into_lang_opt(Enabled(Lang::Fra))`**：**match 命中第一臂** → **`Some(Lang::Fra)`**。

**`into_lang_opt(Disabled)`**：**match 命中第二臂** → **`None`**。


**下面按五种情形各走一遍。**

**先 `from_value("none")`** → `Some(Disabled)`。

**再看 `from_value("fra")`** → `Some(Enabled(Lang::Fra))`。

**再看 `from_value("xxx")`** → `None`。

**再看 `into_lang_opt` 两例** → `Some` / `None`。

**再看「每条例子的输入类型」**——**于是**「都是字符串 `&str`」。

**于是**「`from_value` 收 `&str`」。

**于是**「`into_lang_opt` 收枚举」。

**再看「`Lang::from_code` 返回的类型」**——**于是**「`Option<Lang>`」。

**于是**「`map` 之后是 `Option<QueryGenericLang>`」。

**于是**「与 `from_value` 返回类型一致」。

**再看「`"none"` 例的返回」**——**于是**「`Some(QueryGenericLang::Disabled)`」。

**于是**「测试第一条断言印证」。

**于是**「`assert_eq!` 通过」。

**再看「`"xxx"` 例的返回」**——**于是**「`None`」。

**于是**「不是 `Disabled`」。

**于是**「测试第三条印证」。

**于是**「区分开『认不得』与『禁用』」

**再看「`into_lang_opt` 两例的结果」**——**于是**「`Enabled(Lang::Fra)` 给 `Some(Lang::Fra)`」。

**于是**「`Disabled` 给 `None`」。

**于是**「枚举里关掉的语言与『不认得』都变 `None`」。

**再看「从字符串到枚举的路径」**——**于是**「`from_value` → `Disabled` 或 `Enabled` 或 `None`」。

**于是**「三条出口」。

**于是**「测试都覆盖到了」。

**再看「`into_lang_opt` 消费 `self` 之后」**——**于是**「原枚举不能再使用」。

**于是**「Rust 所有权语义」。

**于是**「调用方要传值而不是传引用」。

**再看「`Lang::from_code` 是关联函数」**——**于是**「用 `Lang::from_code(...)` 调用」。

**于是**「不是方法」。

**于是**「不用实例」。

**再看「`from_value` 的 `if value == "none"`」**——**于是**「Rust 字符串比较」。

**于是**「区分大小写」。

**于是**「`"None"` 不会命中」。

**于是**「会走 `from_code`」。

**再看「`into_lang_opt` 与 `from_value` 的对接」**——**于是**「前者收枚举、后者产枚举」。

**于是**「先 `from_value` 再 `into_lang_opt`」。

**于是**「两处 `"xxx"` 与 `Disabled` 都落 `None`」。

**再看「两条路都得 `None`」**——**于是**「`into_lang_opt(Disabled)` 与 `from_value("xxx")`」。

**于是**「往上层的 `Option<Lang>` 要分辨不清」。

**于是**「本页不推断上游怎么用」。

**再看「`"fra"` 这个码」**——**于是**「`Lang::from_code("fra")` 得 `Some(Lang::Fra)`」。

**于是**「`.map(Enabled)` 成 `Some(Enabled(Lang::Fra))`」。

**于是**「`assert_eq!` 比得相等」。

**于是**「测试第二条通过」。

**再看「`"none"` 与 `Disabled` 的对应」**——**于是**「字面串 `"none"` 不是语言码」。

**于是**「先判它再交给 `from_code`」。

**于是**「它返回 `Some(Disabled)`」。
## 关键取舍

- **用枚举表示「关掉」与「按语言筛」。** 两种状态；代价是「`Disabled` 不带负载」。
- **`"none"` 字符串固定判。** 易懂；代价是「字面量写死在函数里」。
- **`from_value` 返回 `Option` 而非 Result。** 不认得是 `None`；代价是「调用方要自己处理」。
- **`into_lang_opt` 消费 `self`。** 把枚举压成 `Option`；代价是「用了就没了」。
- **`QuerySearchLimit` 用 `u16`、`QuerySearchOffset` 用 `u32`。** 宽度不同；代价是「混用时要注意」。
- **分数用 `f32` 不用 `f64`。** 单精度；代价是「精度本页不讨论」。
- **`PushAssumeNew` 是 `bool` 的别名。** 命名带语义；代价是「它其实就是布尔」。
- **`QueryMetaData` 三项全 `Option`。** 可只给部分；代价是「解构要处理 None」。
- **`ListMetaData` 省了语言项。** 两元；代价是「不能带语言筛选」。
- **测试只测 `from_value`。** 三条断言；代价是「`into_lang_opt` 没测」。


**把 `Lang` 包进枚举**——**于是**「`Disabled` 不用 `Option<Lang>`」。

**derive `PartialEq`**——**于是**「能 `assert_eq!`」。

**测试里 `use super::*`**——**于是**「少写路径」。

**枚举变体用 `Lang` 负载**——**于是**「直接存放语言」。

**`match self` 两臂穷举**——**于是**「加变体会编译报错」。

**测试标 `#[cfg(test)]`**——**于是**「正式构建不带测试」。

**先拦 `"none"` 再查码**——**于是**「不用改 whatlang」。

**两个方法都是 `pub`**——**于是**「外部可用」。

**文件很短**——**于是**「类型与构造放一起」。

**`else` 用一行 `map`**——**于是**「简洁」。

**不写注释**——**于是**「靠名字表达」。

**元组而非具名结构体**——**于是**「要记顺序」。

**代价是**「可读性略差」。
## 边界与常见误解

**再看「`into_lang_opt` 的返回与 `Disabled`」**：**`Disabled` 给的是 `None`，不是 `Some` 里的某种空值。**

**于是**「上层只用 `Option` 判有无」。


- **`QueryGenericLang` 只有两个变体。** 就是 `Enabled(Lang)` 与 `Disabled`。
- **`"none"` 是特殊值。** 它不交给 `Lang::from_code` 去处理。
- **`from_value` 认不得的码返回 `None`。** 它不报错、也不返回 `Disabled`。
- **`into_lang_opt` 是消费 `self` 的。** 其中 `Disabled` → `None`、`Enabled(l)` → `Some(l)`。
- **`QueryMetaData` 三项、`ListMetaData` 两项。** 后者没有语言这一项。
- **`QuerySearchLimit` 是 `u16`、`QuerySearchOffset` 是 `u32`。** 两者宽度不同。
- **测试只覆盖 `from_value`。** 三个断言。

- **四张表：枚举行、别名表、元组表、方法表。** 形状清楚。
- **`Enabled(Lang)` 与 `Disabled` 是两个变体。** 一个带来值一个不带。
- **五个基础别名。** `u16`、`u32`、`bool`、`f32`、`f32`。
- **`into_lang_opt` 的接收者是 `self`。** 不是 `&self`。
- **`from_value` 收 `&str`。** 测试打印的三条都是字符串。
- **`Lang::from_code` 返回 `Option<Lang>`。** `map` 之后仍是 `Option`。
- **别名表『用途』列是按名字理解的。** 源码没写用途说明。
- **`QuerySearchLimit` 是 `u16`、`QuerySearchOffset` 是 `u32`。** 两个宽度不同。
- **`"none"` 返回 `Some(Disabled)`。** 测试第一条断言如此。
- **元组顺序固定为上限、偏移、语言。** `ListMetaData` 少末项。
- **认不得的码是 `None`、不是 `Disabled`。** 测试第三条印证。
- **`QueryGenericLang` 是 `enum` 不是别名。** 所以它才能挂 `impl`。
- **`into_lang_opt(Disabled)` 与 `from_value("xxx")` 都得 `None`。** 两条路殊途同归、结果一样。
- **`QueryGenericLang` 没有命名字段。** 它只有两个变体可以选。
- **`from_value` 三条出口：`Disabled`、`Enabled`、`None`。** 测试都覆盖。
- **`into_lang_opt` 之后原枚举不能再使用。** 消费语义。
- **`QueryMetaData` 与 `ListMetaData` 只差一个 `Option<QueryGenericLang>`。** 前者多。
- **`Lang::from_code` 是关联函数。** 用 `::` 调。
- **偏移 `u32`、上限 `u16`。** 两个宽度。
- **`from_value` 的字符串比较区分大小写。** `"None"` 不命中 `"none"`。
- **`PushAssumeNew` 只是 `bool` 别名。** 不是枚举。
- **两张元组里 `Option` 只一层。** 不是嵌套的 `Option`。
- **`from_value` 产枚举、`into_lang_opt` 收枚举。** 可串起来用。
- **元组成员靠位置不靠名字。** 要记顺序。
- **`Disabled` 与认不得的码往上都是 `None`。** 上游如何区分本页不推断。
## 源码落点

- [`QueryGenericLang` 与别名](/D:/opensource-repos/search/sonic/core/src/executor/types.rs#L9-L29)：`Enabled(Lang)`、`Disabled`、`QuerySearchLimit`、`QuerySearchOffset`、`PushAssumeNew`、`QueryMatchScore`、`QueryResultScore`、`QueryMetaData`、`ListMetaData`。
- [`impl QueryGenericLang`](/D:/opensource-repos/search/sonic/core/src/executor/types.rs#L31-L46)：`from_value` 里 `if value == "none"`、`Lang::from_code(value).map(QueryGenericLang::Enabled)`；`into_lang_opt` 的 `match self`。
- [测试 `it_parses_generic_lang_from_value`](/D:/opensource-repos/search/sonic/core/src/executor/types.rs#L47-L66)：`"none"`、`"fra"`、`"xxx"` 三个断言。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/executor/types.rs`，本页所有符号的出处。
- [`whatlang` crate](https://docs.rs/whatlang)：本页只说明 `Lang` 与 `from_code` 来自这个 crate。

## 与主核 / AI 的关系

这一页是 Sonic executor 的类型定义：`QueryGenericLang`（`Enabled(Lang)` / `Disabled`，`from_value` 把 `"none"` 给 `Disabled`、其余交给 `whatlang` 的 `Lang::from_code`，`into_lang_opt` 把枚举压成 `Option<Lang>`）；五个基础别名（上限 `u16`、偏移 `u32`、`PushAssumeNew` 布尔、两个 `f32` 分数）与两个元组别名（`QueryMetaData` 三项、`ListMetaData` 两项）。需要记住三条边界——`"none"` 的字面量判断、认不得的码返回 `None`、`into_lang_opt` 消费 `self`。
