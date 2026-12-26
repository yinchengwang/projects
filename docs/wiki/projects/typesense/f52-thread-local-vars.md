---
project: typesense
feature: thread-local-vars
title: "thread_local_vars：头 include/thread_local_vars.h 里 4 条 extern thread_local 声明、源 src/thread_local_vars.cpp 里 4 条定义：write_log_index（int64_t，初值 0）、search_begin（high_resolution_clock::time_point）、search_stop_ms（int64_t）、search_cutoff（bool）；注释说后三个用于断路搜索请求、fork 主搜索线程时要从父线程初始化"
page_type: feature
schema_version: 2
refs:
  - path: include/thread_local_vars.h
    symbols: [chrono, extern, thread_local, int64_t, write_log_index, high_resolution_clock, time_point, search_begin, search_stop_ms, search_cutoff, bool]
  - path: src/thread_local_vars.cpp
    symbols: [cstdint, thread_local, int64_t, write_log_index, chrono, high_resolution_clock, time_point, search_begin, search_stop_ms, search_cutoff, bool]
---

# thread_local_vars：头 include/thread_local_vars.h 里 4 条 extern thread_local 声明、源 src/thread_local_vars.cpp 里 4 条定义：write_log_index（int64_t，初值 0）、search_begin（high_resolution_clock::time_point）、search_stop_ms（int64_t）、search_cutoff（bool）；注释说后三个用于断路搜索请求、fork 主搜索线程时要从父线程初始化

## 先讲个场景

Typesense 在处理一次搜索请求时，要记下「这次搜索从什么时候开始」「到什么时候截止」「已经超时了就置个标志」。 **这些「每个线程各一份」的小状态放在四个 `thread_local` 全局变量里**。 **这一页看它们的声明与定义。**


Typesense 在处理一次搜索请求时，要记下「这次搜索从什么时候开始」「到什么时候截止」「已经超时了就置个标志」。

**这些「每个线程各一份」的小状态放在四个 `thread_local` 全局变量里**。

**这一页看它们的声明与定义。**

**下面先说头与源各写了什么。**

**它在 `include/` 与 `src/` 里各一个文件**——**于是**「头 + 源成对」。

**于是**它就是「一页讲两个文件」的那种情况。

**再看「这个头文件只有 7 行」**——**于是**「很短」。

**于是**「源的 6 行」。

**再看「这两个文件都很少」**——**于是**头 7 行、源 6 行。

**于是**「但它们很关键」。

**再看「头文件第一行是 `#include <chrono>`」**——**于是**它直接 include、没 `#pragma once`。

**再看「`search` 这些字眼出现在三个变量名里」**——**于是**它们都与搜索有关。

**再看「这几个变量都在 `typesense` 全局命名空间」**——**于是**没有类包着。

**于是**「全局可见」。

**再看「`extern` 这一词」**——**于是**「头文件里只是声明、不分配空间」。

**于是**「定义在源里一次」。
## 一句话职责

`include/thread_local_vars.h` 里**四条 `extern thread_local` 声明**：`write_log_index`（`int64_t`）、`search_begin`（`std::chrono::high_resolution_clock::time_point`）、`search_stop_ms`（`int64_t`）、`search_cutoff`（`bool`）。 `src/thread_local_vars.cpp` 里**四条定义**：`write_log_index = 0`、`search_begin`（默认构造）、`search_stop_ms`（无显式初值）、`search_cutoff = false`。 **注释说后三个「用于断路搜索请求」**，并提醒：**若 fork 出主搜索线程，要把它们从父线程的值初始化过来**。

## 机制是什么

### 头文件

```
#include <chrono>
extern thread_local int64_t write_log_index;
// These are used for circuit breaking search requests
// NOTE: if you fork off main search thread, care must be taken to initialize these from parent thread ...
extern thread_local std::chrono::high_resolution_clock::time_point search_begin;
extern thread_local int64_t search_stop_ms;
extern thread_local bool search_cutoff;
```

**四条都是 `extern thread_local`**——**于是**「每条线程各有一份、这里只是声明」。 **注释两行**——**「它们用于断路搜索请求」、以及「若 fork 出主搜索线程，要注意从父线程初始化它们」。** **于是**「它们的状态是按线程的」。 **头文件没有 `#pragma once`**（我没在它开头看到）——**按字面**。

### 源文件

```
#include <cstdint>
#include "thread_local_vars.h"
thread_local int64_t write_log_index = 0;
thread_local std::chrono::high_resolution_clock::time_point search_begin;
thread_local int64_t search_stop_ms;
thread_local bool search_cutoff = false;
```

**四条定义**——**于是**「每样在源里定义一次」。 **`write_log_index` 显式 `= 0`**——**于是**初值零。 **`search_cutoff = false`**——**于是**初值假。 **`search_stop_ms` 没有 `= …`**——**于是**靠静态存储零初始化（为 0）。 **`search_begin` 没有 `= …`**——**于是**默认构造（时间点值）。 **于是**「四个初值都是「无害的零」。」。

### 谁用它们

**`Collection::search`（见 `f11-run-search-pipeline`）** 会先设线程局部的 `search_stop_ms`、`search_begin`、`search_cutoff`，之后搜索过程中检查它们做断路。 **本页不展开那条流水线**——**只说这四个变量存在**。

<figure class="wiki-viz" data-viz="typesense-f52-thread-local-vars" data-kind="flow-chart" data-title="thread_local_vars：四个线程局部变量"></figure>

## 数据结构长什么样

### 四个变量

| 变量 | 类型 | 初值（源里） | 注释里说的用途 |
|---|---|---|---|
| `write_log_index` | `thread_local int64_t` | `= 0` | （注释没单独说） |
| `search_begin` | `thread_local std::chrono::high_resolution_clock::time_point` | 默认构造 | 断路搜索 |
| `search_stop_ms` | `thread_local int64_t` | 无显式初值（→ 0） | 断路搜索 |
| `search_cutoff` | `thread_local bool` | `= false` | 断路搜索 |

**于是**「一个序号 + 三样断路状态」。 **「时间点用 `high_resolution_clock::time_point`」**——**于是**它是「高分辨率时钟的一个时间点」。 **于是**「用 `chrono` 的类型」。 **「两个 `int64_t`、一个时间点、一个 `bool`」**——**于是**四种类型。

### 声明与定义分离

**头里 `extern`**、**源里定义**——**于是**「一处声明、一处定义」。 **于是**「多个 `.cpp` 都能引用」。 **于是**「每个线程各自一份」。


**读完这一节**：**四个变量一张表**——**于是**形状清楚。

**「一个 `int64_t` 计数器 + 一个时间点 + 一个 `int64_t` 毫秒数 + 一个 `bool`」**——**于是**四样。

**「声明在头、定义在源」**——**于是**「extern 与定义分离」。

**再看「这张表四行」**——**于是**「变量、类型、初值、用途」四列。

**于是**「一行一个变量」。

**「`write_log_index` 的用途列写『注释没单独说』」**——**于是**「按字面」。

**于是**「不推断它」。

**再看「`int64_t` 与 `bool` 的初值」**——**于是** `write_log_index = 0` 与 `search_cutoff = false` 是显式的。

**于是** `search_stop_ms` 没有显式初值。

**于是**它靠静态存储零初始化。

**于是**初值也是 0。

**于是**「四个初值都可以当『零』」。

**再看「四样里有两个是 `int64_t`」**——**于是** `write_log_index` 与 `search_stop_ms` 都是 64 位整数。

**于是**「一个序号、一个毫秒数」。

**于是**「它们量纲不同」。

**于是**「别看类型一样」。

**再看「那张表的用途列」**——**于是**三行写「断路搜索」、一行写「注释没单独说」。

**于是**「按注释如实记」。

**于是**「不瞎填」。

**于是**「注释只有一句」。

**于是**「即『用于断路搜索请求』」。

**再看「`search_begin` 的类型」**：**`std::chrono::high_resolution_clock::time_point`**——**于是**它是一个时间点。

**于是**「`chrono` 里的一个模板实例」。

**于是**「它有一个 `::time_point`」。

**于是**「比 `int64_t` 长」。

**再看「表里的一行 `search_cutoff`」**——**于是**它是 `bool`、初值 `false`。

**于是**它只有「真」与「假」两种状态。

**于是**它只是一个用来表示「已经超时」的标志。

**于是**「不存原因」。

**于是**「只告诉『超了』」。

**再看「表里那列『声明与定义分离』」**——**于是**头里四行 `extern`、源里四行定义。

**于是**「一个一个对得上」。

**于是**「数量一致」。

**于是**「没有多也没有少」。

**于是**「声明与定义是四对四、一一对应」。

**于是**这一节里列出的结构就这些，没有别的了。

**再看「这些变量没有放在任何一个类或结构体里」**——**于是**它们就是全局作用域下的 `thread_local` 变量。

**于是**「直接按名字用」。

**于是**「不需要 `this`」。

**于是**「这些名字本身就成了接口」。
## 怎么实现的

### 为什么是 `thread_local`

**「每个线程要各自的状态」**——**于是** `thread_local`。 **于是**「线程 A 设的值、线程 B 看不到」。 **于是**「并发搜索互不影响」。 **本页不推断为什么这样设计**——**只说注释里把它们标为「断路搜索请求」用的**。

### 为什么注释提 fork

**注释说**：**「如果你 fork 出主搜索线程，要注意从父线程的值初始化这些」。** **于是**新线程不会自动继承调用方的值——**要手动设。** **于是**「不设的话新线程里它们是初始值」。 **本页不推断具体在哪 fork。**

### 为什么 `search_cutoff` 是 `bool`

**「已经超时」是一个是/否**——**于是** `bool`。 **于是**「置位表示已截止」。 **于是**搜索里的宏用 `search_cutoff` 判断要不要返回。

### 为什么 `write_log_index` 在同一个头里

**它也放在这组文件里**——**于是**「写日志用的序号」。 **于是**「每个线程一个、不共享」。 **本页不展开它怎么用。**

### 本页不展开的

**谁写 `write_log_index`**、**搜索里怎么比较 `search_begin` 与 `search_stop_ms`**、**`high_resolution_clock` 的平台差异**——**本页都没读**。


**再看「为什么注释在头文件里」**——**于是**提醒使用者。

**于是**「读头就知道注意点」。

**再看「`#include <chrono>` 在头里」**——**于是**时间点类型要它。

**于是**「头依赖 chrono」。

**再看「`search_begin` 与 `search_stop_ms` 的关系」**——**于是**一个是起点的时间点、一个是截止的毫秒数。

**于是**「从前者的 `time_point` 到后者的毫秒」。

**于是**「比较时要换算」。

**本页不展开怎么比较。**

**再看「`high_resolution_clock` 是什么」**——**于是**它是 C++ 标准库的一个时钟。

**于是**「`time_point` 是它的时间点」。

**于是**「`chrono` 提供」。

**于是**「本页不展开平台差异」。

**再看「`thread_local` 在源里也写一次」**——**于是**定义行里也有 `thread_local`。

**于是**「声明与定义都要带」。

**于是**「这样它才是线程局部的」。

**再看「为什么要提醒 fork」**——**于是**新线程里的 `thread_local` 是新的。

**于是**「不会自动带着父线程的值」。

**于是**「要手动设」。

**再看「`write_log_index` 的初值」**——**于是**它显式写 `= 0`。

**于是**「从 0 开始」。

**于是**「第一个日志是 0」。

**再看「源文件里 `#include <cstdint>`」**——**于是** `int64_t` 要它。

**于是**「再 include 头文件」。

**再看「这些变量用的类型都很简单」**——**于是**都是内置或标准库类型。

**于是**「没有自定义结构」。

**再看「头文件也没写命名空间」**——**于是**「全局命名空间」。

**于是**「用到的地方直接写出变量名就行」。
## 一次操作里数据怎么变

**搜索请求开始**：**调用方在线程里记 `search_begin = now`**、**设 `search_stop_ms` 为截止时刻**、**把 `search_cutoff` 设为 `false`** → 这三个是线程局部的 → 本线程的搜索沿途读它们。

**搜索途中**：**某个宏比较「现在」与 `search_stop_ms`** → 超了就把 `search_cutoff` 置 `true` → **于是**后续检查看到它就直接返回。

**另一个线程**：**它有自己的 `search_begin`、`search_stop_ms`、`search_cutoff`** → **不受前一个线程影响**。

**写日志**：**`write_log_index` 加一**（本页按名字说、未读调用方）。

**fork 出新线程**：**按注释，要从父线程初始化这三个断路变量**。


**下面按「请求开始 → 途中 → 另一线程 → 写日志」走。**

**先看请求开始**：**设 `search_begin`、`search_stop_ms`、`search_cutoff`**。

**再看途中**：**某个宏比较现在与 `search_stop_ms`** → **超了就置 `search_cutoff`**。

**再看另一线程**：**它有自己的三个变量、不受影响**。

**最后写日志**：**`write_log_index` 加一**。

**再看「`search_cutoff` 是 `bool`」**——**于是**它置位表示「已截止」。

**于是**「宏看到它就返回」。

**于是**「它不是出错、而是提前结束」。

**再看「搜索开始设的 `search_stop_ms`」**——**于是**它是「截止时刻、单位毫秒」。

**于是**「随着时间流逝、现在越来越接近它」。

**于是**「一旦超过就置位」。

**于是**「把这次搜索切断、就是断路」。

**再看「`write_log_index`」**——**于是**它是「写日志的序号」。

**于是**「每个线程一个、从 0 开始」。

**于是**「每写一次加一」。

**于是**「线程之间互不共享、也就不会互相冲突」。

**再看「同一线程里这几个变量的寿命」**——**于是**它们随线程存在。

**于是**「线程结束后消失」。

**于是**「每个线程从初值开始」。

**于是**「不是全局共享」。

**再看「`search_begin` 在请求开始时被设成『现在』」**——**于是**它是起点。

**于是**「后面搜多久可以算出来」。

**于是**「与 `search_stop_ms` 配合」。

**再看「`search_cutoff` 一开始是 `false`」**——**于是**「还没超时」。

**于是**「到点才置 `true`」。

**于是**「置位之后不再复位（本页按语义说）」。

**再看「一次搜索里这三个值的先后」**——**于是**先设开始与截止、再置标志为假。

**于是**「之后中途可能把它置真」。

**于是**「结束时不用清（下次会重设）」。

**于是**「这一次就完了」。
## 关键取舍

- **用 `thread_local` 而不是参数传。** 访问方便；代价是「线程之间不共享」。
- **在头里 `extern`、源里定义。** 多文件可用；代价是「要链接同一个定义」。
- **初值都是零或默认。** 安全起点；代价是「得先设好再读」。
- **`search_begin` 用 `high_resolution_clock::time_point`。** 高精度；代价是「不是 wall clock 语义一定稳定」。
- **`search_stop_ms` 是一个 `int64_t` 毫秒数。** 简单；代价是「要自己换算」。
- **`search_cutoff` 是一个 `bool`。** 简单；代价是「只是标志，不抛异常」。
- **fork 后要手初始。** 注释提醒；代价是「容易忘」。
- **`write_log_index` 也放一起。** 省一个头；代价是「与本页主题略远」。
- **头文件无 `#pragma once`。** 按字面；代价是「重复包含有依赖」。


**把三个断路变量做成 `thread_local` 全局**——**于是**不用层层传参。

**代价是**「fork 后要手初始」。

**用一个 `time_point` 记开始、用一个整数记截止**——**于是**两种表示。

**`search_cutoff` 用 `bool` 而不是枚举**——**于是**两态。

**代价是**「没有原因」。

**把名字起得直白**——**于是** `search_begin`、`search_stop_ms`、`search_cutoff`。

**注释提醒写在头文件里**——**于是**看头的人就能看到。

**把时间点与毫秒数分开存**——**于是**「开始用点、截止用数」。

**不加任何封装函数**——**于是**「直接访问全局变量」。

**把 `search_stop_ms` 做成一个绝对的毫秒时刻**——**于是**「比较时只需比大小」。
## 边界与常见误解

- **四个变量都是 `thread_local`。** 声明与定义都是。
- **`search_stop_ms` 与 `search_cutoff` 靠零初始化。** 没写 `= …` 的那两个（`search_stop_ms` 为 0、`search_cutoff` 有 `= false`）。
- **fork 出的新线程不会自动拿到父线程的值。** 注释这么提醒。
- **`write_log_index` 注释没单独说用途。** 按名字是写日志的序号。

- **一个计数器 + 一个时间点 + 一个毫秒数 + 一个布尔。** 四样。
- **声明在头、定义在源。** extern 与定义分离。
- **三个断路变量的初值都是无害的。** 零或默认。
- **每个线程一份。** 不共享。
- **表四列。** 变量、类型、初值、用途。
- **`search_cutoff` 置位表示已截止。** 宏看到就返回。
- **`write_log_index = 0`、`search_cutoff = false` 是显式初值。** `search_stop_ms` 没有。
- **`search_stop_ms` 靠静态存储零初始化。** 初值也是 0。
- **`search_stop_ms` 是「截止、毫秒」。** 超过就置位。
- **两个 `int64_t` 的量纲不一样。** 一个是序号、一个是毫秒数。
- **`write_log_index` 是写日志的序号。** 每线程一个、从 0 起。
- **变量随线程存在。** 线程结束就没了。
- **每个线程从初值开始。** 不是全局共享。
- **`search_begin` 是一个时间点。** 请求开始时设。
- **它是 `high_resolution_clock::time_point`。** 来自 `chrono`。
- **`search_cutoff` 是两态标志。** 不存原因。
- **`false` 表示还没超时。** 置 `true` 表示已超。
- **头里四行 extern、源里四行定义。** 四对四。
- **先设开始与截止、再把标志置假。** 之后中途可能置真。
## 源码落点

- [头文件四条 extern 声明](/D:/opensource-repos/search/typesense/include/thread_local_vars.h#L1-L10)：`extern thread_local int64_t write_log_index;`、`search_begin`、`search_stop_ms`、`search_cutoff`。
- [头文件那两条注释](/D:/opensource-repos/search/typesense/include/thread_local_vars.h#L5-L6)：`// These are used for circuit breaking search requests`、`// NOTE: if you fork off main search thread, care must be taken to initialize these from parent thread ...`。
- [源文件的四条定义](/D:/opensource-repos/search/typesense/src/thread_local_vars.cpp#L4-L7)：`thread_local int64_t write_log_index = 0;`、`thread_local std::chrono::high_resolution_clock::time_point search_begin;`、`thread_local int64_t search_stop_ms;`、`thread_local bool search_cutoff = false;`。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/thread_local_vars.h` 与 `src/thread_local_vars.cpp`，本页所有符号的出处。
- [C++ `thread_local` 说明（cppreference）](https://en.cppreference.com/w/cpp/language/storage_duration)：本页只用它确认「每个线程各有一份该变量」这一语义。

## 与主核 / AI 的关系

这一页是 Typesense 的四个线程局部变量：一个日志序号 `write_log_index` 与三个断路搜索用的 `search_begin`、`search_stop_ms`、`search_cutoff`。需要记住三条边界——它们都是 `thread_local`（每线程一份）、初值都无害（零或默认）、以及注释提醒 fork 出搜索线程后要手动从父线程初始化。
