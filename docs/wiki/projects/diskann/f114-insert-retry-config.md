---
project: diskann
feature: insert-retry-config
title: "InsertRetry：三个私有字段（max_retries 与 retry_if_candidates_shorter_than 各为 NonZeroU32、saturate_on_last_attempt 为 bool）与两个判定（should_retry 看「非最后一次 且 候选数 < 阈值」；should_saturate 看「开关开着 且 是最后一次」）"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/config/experimental.rs
    symbols: [InsertRetry, NonZeroU32, NonZeroUsize, ToNonZeroUsize, Debug, Clone, PartialEq, max_retries, retry_if_candidates_shorter_than, saturate_on_last_attempt, new, to_nonzero_usize, saturate_on_last_attempt, should_saturate, should_retry, attempt, num_candidates]
---

# InsertRetry 是 graph/config/experimental.rs 里的实验性配置（derive Debug, Clone, PartialEq）：三个字段 max_retries: NonZeroU32、retry_if_candidates_shorter_than: NonZeroU32、saturate_on_last_attempt: bool；new 直接存三样；getter 转成 NonZeroUsize；should_retry(attempt, num_candidates) = 非最后一次 且 候选数 < 阈值；should_saturate(attempt) = 开关 且 attempt == max_retries-1

## 先讲个场景

插入一个点进图，**搜索 + 剪枝之后邻接表里候选太少**（度数不够）——**于是**这次插入质量不好。 **DiskANN 有个实验性做法**：**「搜得不够就再搜，把窗口加大再试」。** **决定「试几次、什么时候试、最后一次还要不要补」的配置就是 `InsertRetry`。**


插入一个点进图，搜索 + 剪枝之后邻接表里候选太少（度数不够），这次插入质量不好。

**DiskANN 有个实验性做法**：**「搜得不够就再搜，把窗口加大再试」。**

**决定「试几次、什么时候试、最后一次还要不要补」的配置就是 `InsertRetry`。**

**下面看它三个字段、三个取值方法与两个判定。**

**一句话**：**这是一个「实验性插入重试」的配置对象。**

**它的文件名 `experimental.rs`**——**于是**它是「实验性配置」那一组。

**于是**这里的配置可能变化。

**再看一眼类别**：**它不是枚举、不是 trait、是一个 struct**——**于是**它就是一个配置值。

**再看「插入」这个词」**——**于是**它只与「插入」有关、与「搜索」无关。

**补一句**：**它的量词是「试」**——**于是**它跟「重试」有关。
## 一句话职责

`diskann/src/graph/config/experimental.rs` 的 `pub struct InsertRetry`（`#[derive(Debug, Clone, PartialEq)]`）有**三个私有字段**：`max_retries: NonZeroU32`、`retry_if_candidates_shorter_than: NonZeroU32`、`saturate_on_last_attempt: bool`。 **`new(...)` 原样存进去**；**三个 getter**（`max_retries()`、`retry_if_candidates_shorter_than()` 返回转好的 `NonZeroUsize`，`saturate_on_last_attempt()` 返回 `bool`）；**两个判定**：`should_retry(attempt, num_candidates)` 与 `should_saturate(attempt)`。

## 机制是什么

### 三个字段

```
#[derive(Debug, Clone, PartialEq)]
pub struct InsertRetry {
    max_retries: NonZeroU32,
    retry_if_candidates_shorter_than: NonZeroU32,
    saturate_on_last_attempt: bool,
}
```

**两个「非零」整数**——**于是**「至少 1」、**不会为零**（`NonZeroU32`）。 **一个 `bool`**——**于是**一个开关。 **注释里说**：**`retry_if_candidates_shorter_than` 是「相对于父配置的 `max_degree`」的**——**于是**它是相对值。 **于是**「试几次、阈值多少、要不要饱和」。

### `new`

```
pub fn new(max_retries: NonZeroU32, retry_if_candidates_shorter_than: NonZeroU32, saturate_on_last_attempt: bool) -> Self
```

**三个参数、无校验**——**于是**它只是字段赋值。 **于是**「非零由类型保证」。

### 三个 getter

```
pub fn max_retries(&self) -> NonZeroUsize { self.max_retries.to_nonzero_usize() }
pub fn retry_if_candidates_shorter_than(&self) -> NonZeroUsize { ... }
pub fn saturate_on_last_attempt(&self) -> bool { self.saturate_on_last_attempt }
```

**前两个把 `NonZeroU32` 转成 `NonZeroUsize`**——**于是**方法返回「平台大小的非零整数」。 **第三个直接返回 `bool`**。 **于是**「取出来就能用」。

### `should_retry(attempt, num_candidates)`

```
pub fn should_retry(&self, attempt: usize, num_candidates: usize) -> bool {
    attempt != (self.max_retries().get() - 1)
        && num_candidates < self.retry_if_candidates_shorter_than().get()
}
```

**两条**：**`attempt != max_retries - 1`（不是最后一次）**、**`num_candidates < 阈值`（候选数低于阈值）**。 **于是**「不是最后一次 且 候选不够」才重试。 **「最后一次 **`attempt == max_retries - 1`** 时**——**于是** `should_retry` 为假。 **于是**最后一次不再重试。

### `should_saturate(attempt)`

```
pub fn should_saturate(&self, attempt: usize) -> bool {
    self.saturate_on_last_attempt() && (attempt == (self.max_retries().get() - 1))
}
```

**两条**：**开关为真**、**`attempt == max_retries - 1`**。 **于是**「打开开关、且正好最后一次」才饱和。

### 文档里说的三步

**类注释写**：**①搜完并剪枝后，看「插入点邻接表的候选数」；若低于 `retry_if_candidates_shorter_than`，把搜索窗口大小翻倍再试**；**②反复 `max_retries` 次、每次再扩大搜索列表**；**③最后一次若 `saturate_on_last_attempt` 开着，剪枝后对候选邻接表饱和以提升度数**。 **于是**「搜 → 看够不够 → 翻倍再搜 → 最后饱和」。

<figure class="wiki-viz" data-viz="diskann-f114-insert-retry-config" data-kind="flow-chart" data-title="InsertRetry：候选太少就重试，最后一次饱和补度"></figure>

## 数据结构长什么样

### 字段表

| 字段 | 类型 | 含义 |
|---|---|---|
| `max_retries` | `NonZeroU32` | 最多重试几次 |
| `retry_if_candidates_shorter_than` | `NonZeroU32` | 候选低于此值就重试（相对 `max_degree`） |
| `saturate_on_last_attempt` | `bool` | 最后一次是否强制饱和 |

**两个非零数、一个布尔**——**于是**「次数、阈值、开关」。 **「都是私有字段」**——**于是**外部只能经 getter。 **「`NonZeroU32`」**——**于是**「至少 1」。 **「`to_nonzero_usize`」**——**于是**getter 返回另一个类型的「非零」——**`NonZeroUsize`**。

### 两个判定方法

**`should_retry(&self, attempt: usize, num_candidates: usize) -> bool`** 与 **`should_saturate(&self, attempt: usize) -> bool`**——**于是**「尝试序号从 0 数」。 **于是**「`max_retries - 1` 是最后一次的下标」。 **「减法不会下溢」**——**注释说因为 `max_retries` 非零**——**于是**不用额外判断。

### 从 `ToNonZeroUsize` 来

**文件里 `use super::ToNonZeroUsize;`**——**于是** `to_nonzero_usize()` 是这个 trait 的方法。 **于是**「`NonZeroU32 → NonZeroUsize`」靠它。


**读完这一节**：**一个结构、三个私有字段、三个 getter、两个判定、一个 `new`**——**于是**它的形状很清楚。

**「派生三个 trait」**——**于是**能打印、能克隆、能比较相等。

**「`NonZeroU32` 是大写开头」**——**于是**它是类型、不是别名**。

**再看那个 `ToNonZeroUsize`**：**它是 `super::` 里的一个 trait**——**于是**它定义在本目录的上一级（`config`）。

**于是** `to_nonzero_usize()` 这个方法从那个 trait 来。

**于是**两个 getter 用它把 `NonZeroU32` 变成 `NonZeroUsize`。

**再看「`#[derive(Debug, Clone, PartialEq)]` 里没有 `Default`」**——**于是**它没有默认值。

**于是**必须经 `new` 构造。

**它也没有 `Copy`**——**于是**复制要 `Clone`。

**再看「两个 `NonZeroU32` 字段」**：**`max_retries` 与 `retry_if_candidates_shorter_than`**——**于是**两者类型相同。

**于是**「都是非零、都是 u32」。

**而 `saturate_on_last_attempt` 是 `bool`**——**于是**「一个是开关」。

**于是**「两个数 + 一个开关」。

**再看「`new` 的参数与字段同名」**——**于是**构造时直接 `Self { 字段: 参数 }`。

**于是**「参数即字段」。

**于是**读 `new` 就能知道字段的意思。

**再看「这一节的表」**：**三行对应三个字段**——**于是**字段名、类型、含义一一列出。

**于是**「读表就懂」。

**于是**「三个字段一句话能说清」。

**下面进正文。**

**再看那句「注释里说它是相对 `max_degree` 的」**——**于是**阈值不是绝对数字，而是跟「最大度数」成比例。

**于是**图越大、阈值也跟着变。

**于是**「相对值而不是绝对值」是这一字段的一个要点。

**再看一遍那个「三个字段的顺序」**——**于是**「次数 → 阈值 → 开关」**。

**于是**读字段表就能记住。

**再看「`NonZeroUsize` 与 `NonZeroU32` 不同」**——**于是**getter 改变了整数类型。

**于是**「字段是 32 位无符号、返回是平台大小」。

**于是**「不是同一个类型」。

**再看「这一段最后提的一句」**——**于是**「两字段同类型、一字段 bool」。

**于是**「结构很简单」。

**于是**「两个同类型字段、一个布尔」就够了。

**下面进入正文，逐节说。**
## 怎么实现的

### 为什么用 `NonZeroU32`

**「至少试一次」是硬保证**——**于是** `NonZeroU32` 让「0 次」不可能。 **于是** `max_retries - 1` 不会下溢（注释这么说）。 **「阈值为 `NonZeroU32`」**——**于是**「阈值至少是 1」。

### 为什么最后一个 getter 返回 `bool` 而不是转换

**开关本来就是 `bool`**——**于是**不需要 `NonZero`。 **于是**三个 getter 里两个返回 `NonZeroUsize`、一个返回 `bool`。

### 为什么有两个判定方法

**「要不要重试」与「要不要饱和」是两件事**——**于是**两个方法。 **「重试」看的是「本次不是最后一次 且 候选不够」**；**「饱和」看的是「开关开着 且 本次是最后一次」**。 **于是**两者条件不同。 **于是**「最后一次」在 `should_retry` 里是「不重试」、在 `should_saturate` 里是「可能饱和」。

### 为什么叫 `experimental.rs`

**文件在 `graph/config/experimental.rs`**——**于是**它被标为「实验性」。 **「类注释第一句」**——**「An experimental addition to index construction」**——**于是**它可能不是稳定行为。

### 本页不展开的

**谁调用它**、**「翻倍搜索窗口」在哪里做**——**本页只读这个配置文件**。


**再看类注释那三步**：**第一步「搜完并剪枝后看候选数」、第二步「重复 `max_retries` 次」、第三步「最后一次若开关开着就饱和」。**

**于是**「翻倍窗口」这件事在别处做、本文件只提供配置与判断。

**再看那个「邻接表候选数」**——**注释说它是「插入点的邻接表的候选数」**——**于是**看的是「这个点自己的边」。

**于是**「不够就从这里补」。

**再看那个 `saturate_on_last_attempt()`**——**它只是返回字段值**——**于是**getter 没有别的逻辑。

**于是**三个 getter 都一样简单。

**再看「为什么是 `experimental`」**——**于是**文件名就是「实验」。

**于是**它是一件「可能还在试」的东西。

**再看「`should_retry` 为什么不看开关」**——**于是**「重试」不受那个 `saturate` 开关影响。

**于是**「两个开关互不干涉」。

**再看「`should_saturate` 里的括号」**——**于是**只是把 `attempt == max_retries - 1` 括起来、运算顺序清楚。

**再看「为什么写 `saturate_on_last_attempt()` 而不是字段`」**——**于是**它用 getter、不用字段直取。

**于是**「对外统一经方法」。

**再看「为什么 `new` 没有校验」**——**于是**它相信调用方给合规的值。

**于是**「零是靠类型挡、不是靠运行时查」。

**再看「这一段说的东西」**——**它其实就是三个字段 + 两个判定**。
## 一次操作里数据怎么变

**构造**：**`InsertRetry::new(max_retries, retry_if_candidates_shorter_than, saturate_on_last_attempt)`** → 三个字段原样存 → 得到配置。 **于是**「同值构造」。

**取用**：**`max_retries()`** → `NonZeroUsize`；**`retry_if_candidates_shorter_than()`** → `NonZeroUsize`；**`saturate_on_last_attempt()`** → `bool`。

**判断重试**：**`should_retry(attempt, num_candidates)`** → **`attempt != max_retries - 1` 且 `num_candidates < 阈值`** → `true` 才重试。 **最后一次** → 为 `false`。

**判断饱和**：**`should_saturate(attempt)`** → **`saturate_on_last_attempt() && attempt == max_retries - 1`** → `true` 才饱和。 **开关关** → 为 `false`。


**下面把「造 → 读 → 判」三步走一遍。**

**先看构造**：**三个参数原样存进三个字段**——**于是**它只是「值对象」。

**再看读**：**三个 getter 各自返回**——**于是**「两个非零 usize 与一个 bool」。

**最后看判**：**两个方法各有两个条件**——**于是**「重试与饱和分别在什么情况下发生」。

**再看 `should_retry` 的两个条件**：**第一个 `attempt != max_retries - 1`** 是「不是最后一次」；**第二个 `num_candidates < 阈值`** 是「候选不够」。

**于是**「最后一次不重试」「候选够了不重试」。

**而 `should_saturate` 的两个条件**：**开关开着**、**`attempt == max_retries - 1`**。

**于是**「只在那最后一次饱和」。

**再看「减一的前提」**——**注释说「减法不会下溢，因为 `max_retries` 非零」**——**于是** `NonZeroU32` 保证它至少为 1。

**于是**`max_retries - 1` 至少为 0。

**于是**「最后一次的下标」总是合法的。

**再看一个「`max_retries` 是 1」的情况**：**`attempt != 0` 永远为假（`attempt` 至少 0）**——**于是** `should_retry` 在 `attempt==0` 时为假。

**于是**「只试一次就不重试」。

**而 `should_saturate(0)`**——**于是** `0 == 0` 为真 → **开关开着就饱和**。

**再看 `max_retries` 是 2、候选不够的情况**：**`attempt=0` → `0 != 1` 真、候选不足真 → 重试**；**`attempt=1` → `1 != 1` 假 → 不重试**。

**于是**「一次重试后停在最后一次」。

**再看那个 `num_candidates < 阈值`**——**于是**它是严格小于、不是小于等于。

**于是**「刚好等于阈值」不算不够。

**再看「`attempt` 到底是什么」**——**于是**它是「第几次尝试」的序号、0 起。

**于是**「最后一试」是 `max_retries - 1`。

**再看 `should_retry` 里那个 `&&`**——**于是**它是「且」、两个条件同时成立。

**于是**「只要有一个不成立就不重试」。

**而 `should_saturate` 同样是 `&&`**——**于是**两个条件同时成立。

**再看一个例子**：**`max_retries=3`、`attempt=0` 与 `attempt=1` 都可能重试**——**于是**「前两次可重试、第三次不可」。

**于是**「最多试三次、后两次里可重试」。

**再看「`saturate_on_last_attempt()` 在里面被调用」**——**于是** `should_saturate` 用的是 getter。

**而 `should_retry` 用的是另外两个 getter**——**于是**「三个 getter 在两个判定里都被用到」。

**这一段到这里就结束了。**
## 关键取舍

- **三个字段私有。** 只能经 getter 读；代价是「不能直接改字段」。
- **用 `NonZeroU32`。** 保证至少 1；代价是「调用方要用非零类型」。
- **getter 转 `NonZeroUsize`。** 平台大小；代价是「要转一下」。
- **`should_retry` 看两个条件。** 简单；代价是「最后一次绝不重试」。
- **`should_saturate` 也看两个条件。** 简单；代价是「必须开着开关才会饱和」。
- **没有校验。** `new` 直接存；代价是「阈值合法性由调用方负责」。
- **derive `Debug, Clone, PartialEq`。** 能打印、能比；代价是「多了这些 impl」。
- **注释说「相对 `max_degree`」。** 于是阈值是相对的；代价是「要看父配置」。


**把「判定」写成方法而不是让调用方自己比**——**于是**「最后一次」的边界只在一处定义。

**把两个判定拆开**——**于是**「重试」与「饱和」各管各的。

**把三个值都存成「构造时就定」**——**于是**配置对象不可变（字段私有、没有 setter）。

**把「最后一次」的下标算成 `max_retries - 1`**——**于是** `attempt` 从 0 数。

**没有写「从哪读这份配置」**——**于是**它是纯粹的数据对象。

**把「饱和」做成一个布尔**——**于是**它只有开或关。

**这里不再多说了**——**于是**本页的取舍就这些。

**把阈值定为相对值**——**于是**它跟随 `max_degree`。

**于是**「阈值相对化」也是它的一个取舍。

**代价是**「要看父配置才知道绝对值」。

**这一段也就讲完了，不再多说。**

**下面进入边界与常见误解。**
## 边界与常见误解

- **`should_retry` 在最后一次总是 false。** 因为 `attempt != max_retries - 1` 不成立。
- **`should_saturate` 只在开关开着、且是最后一次时 true。**
- **`attempt` 从 0 数。** 最后一次是 `max_retries - 1`。
- **阈值是相对 `max_degree` 的。** 注释的原话。
- **减一不会下溢。** 注释说因为 `max_retries` 非零。

- **三个字段都是私有的。** 外部只能经 getter 读。
- **派生 `Debug, Clone, PartialEq`。** 没有 `Copy`。
- **`NonZeroU32` 不是别名。** 它是类型。
- **两个 getter 用 `to_nonzero_usize` 转换。** 这个方法来自 `ToNonZeroUsize` trait。
- **`should_retry` 的两条件。** 非最后一次、候选不足。
- **`should_saturate` 的两条件。** 开关开、最后一次。
- **没有 `Default`。** 必须经 `new` 构造。
- **`max_retries - 1` 不会下溢。** 因为非零。
- **没有 `Copy`。** 复制要用 `Clone`。
- **`max_retries == 1` 时 `should_retry(0, …)` 为假。** 因为 `0 != 0` 不成立。
- **此时 `should_saturate(0)` 为真。** 如果开关开着。
- **参数与字段同名。** `new` 里就是直接地把三个参数做赋值。
- **`max_retries == 2` 时尝试两次。** 第一次可重试、第二次不重试。
- **`num_candidates < 阈值` 是严格小于。** 等于阈值不重试。
- **三个字段一句话能说清。** 次数、阈值、开关。
- **阈值相对 `max_degree`。** 不是绝对数。
- **`attempt` 是第几次尝试、0 起。** 最后是 `max_retries - 1`。
- **两个判定都是「且」。** 用 `&&`。
- **`should_retry` 与 `should_saturate` 是两个独立判定。** 互不影响。
- **字段是 `NonZeroU32`、getter 返回 `NonZeroUsize`。** 不是同一类型。
- **`max_retries=3` 时前两次可重试。** 第三次不可。
- **三个 getter 都被判定方法用到。** 一个都没浪费。
- **两个字段的类型相同。** 它们都是 `NonZeroU32` 类型。
- **阈值是相对于 `max_degree` 的**——**于是**它是一个相对值、而并不是绝对数。
## 源码落点

- [`InsertRetry` 的定义与三个字段](/D:/opensource-repos/vector/diskann/diskann/src/graph/config/experimental.rs#L25-L33)：`#[derive(Debug, Clone, PartialEq)] pub struct InsertRetry { max_retries: NonZeroU32, retry_if_candidates_shorter_than: NonZeroU32, saturate_on_last_attempt: bool }`。
- [`new` 的三参数构造](/D:/opensource-repos/vector/diskann/diskann/src/graph/config/experimental.rs#L36-L46)：`pub fn new(max_retries: NonZeroU32, retry_if_candidates_shorter_than: NonZeroU32, saturate_on_last_attempt: bool) -> Self`。
- [三个 getter](/D:/opensource-repos/vector/diskann/diskann/src/graph/config/experimental.rs#L48-L58)：`max_retries(&self) -> NonZeroUsize`、`retry_if_candidates_shorter_than(&self) -> NonZeroUsize`、`saturate_on_last_attempt(&self) -> bool`。
- [`should_saturate` 的条件](/D:/opensource-repos/vector/diskann/diskann/src/graph/config/experimental.rs#L60-L63)：`self.saturate_on_last_attempt() && (attempt == (self.max_retries().get() - 1))`。
- [`should_retry` 的条件](/D:/opensource-repos/vector/diskann/diskann/src/graph/config/experimental.rs#L65-L69)：`attempt != (self.max_retries().get() - 1) && num_candidates < self.retry_if_candidates_shorter_than().get()`。
- [类注释里的三步](/D:/opensource-repos/vector/diskann/diskann/src/graph/config/experimental.rs#L11-L23)：`After search and prune, inspect the number candidates…`、`Repeat this process for max_retries attempts`、`On the last attempt, if saturate_on_last_attempt is enabled…`。

## 参考

- [DiskANN 源码仓库](https://github.com/microsoft/DiskANN)：`diskann/src/graph/config/experimental.rs`，本页所有符号的出处。
- [Rust `NonZeroU32` 文档](https://doc.rust-lang.org/std/num/struct.NonZeroU32.html)：本页只用它确认「非零整数类型、有一定不为零的不变量」这一语义。

## 与主核 / AI 的关系

这一页是 DiskANN 的实验性插入重试配置 `InsertRetry`：三个私有字段（最多重试次数、候选阈值、最后一次是否饱和），`new` 直接存、三个 getter 转成 `NonZeroUsize` 或 `bool`，两个判定 `should_retry` 与 `should_saturate` 各看两个条件。需要记住三条边界——`attempt` 从 0 数、最后一次 `should_retry` 恒为假、以及阈值是相对 `max_degree` 的。
